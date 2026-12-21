import re
from random import randint
from time import sleep
from typing import List, Set, Tuple

import httpx
from flask import current_app
from flask_babel import lazy_gettext as _l
from sqlalchemy import func

from app.extensions import db
from app.local_names import actor_handle, actor_to_blocklist, local_named, split_local_name  # noqa: F401 (actor_to_blocklist: the views' name)
from app.storefront import primary_domain
from app.local_only import hidden_here
from app.models import Blocklist, BannedInstances, BlocklistItem, User, Community, Feed
from app.utils import get_request
import app.activitypub.util as activitypub_util   # the module: it reaches this one through app.api.alpha


def apply_blocklist_url_rules(field) -> bool:
    """Validates and normalises the url field of a blocklist form. Adds errors to the field and returns False if invalid."""
    url = (field.data or '').strip()
    if url.lower().startswith('/b/'):
        url = url[3:]
    url = url.lower()
    field.data = url

    if url == '':
        field.errors.append(_l('Url is required.'))
        return False
    if '-' in url:
        field.errors.append(_l('- cannot be in Url. Use _ instead?'))
        return False
    if not re.fullmatch(r'[a-z0-9_]+', url):
        field.errors.append(_l('Blocklist urls can only contain letters, numbers, and underscores.'))
        return False

    if db.session.query(Blocklist).filter(Blocklist.machine_name == url, Blocklist.ap_id == None).first():
        field.errors.append(_l('A blocklist with this url already exists.'))
        return False
    # the blocklist is named on the primary domain (the only one it is served on), beside that domain's own names
    if db.session.query(Community).filter(local_named(Community, url, primary_domain())).first():
        field.errors.append(_l('A community with this url already exists.'))
        return False
    if db.session.query(Feed).filter(local_named(Feed, url, primary_domain())).first():
        field.errors.append(_l('A feed with this url already exists.'))
        return False
    user = db.session.query(User).filter(local_named(User, url, primary_domain())).first()
    if user is not None:
        if user.deleted:
            field.errors.append(_l('This name was used in the past and cannot be reused.'))
        else:
            field.errors.append(_l('This name is in use already.'))
        return False
    return True


def search_for_blocklist(address: str, allow_fetch: bool = True):
    """address is in the format %blocklistname@server.tld"""
    if address.startswith('%'):
        address = address[1:]
    if '@' not in address:
        return None
    name, server = address.lower().split('@', 1)

    banned = db.session.query(BannedInstances).filter_by(domain=server).first()
    if banned:
        reason = f" Reason: {banned.reason}" if banned.reason is not None else ''
        raise Exception(f"{server} is blocked.{reason}")  # todo: create custom exception class hierarchy

    if current_app.config['SERVER_NAME'].lower() == server:
        return db.session.query(Blocklist).filter_by(machine_name=name, ap_id=None).first()

    already_exists = db.session.query(Blocklist).filter_by(ap_id=f'{name}@{server}').first()
    if already_exists:
        return already_exists
    elif not allow_fetch:
        return None

    # Look up the profile address of the Blocklist using WebFinger. The % prefix tells the remote server that we are
    # looking for a blocklist, not a user/community/feed with the same name.
    resource = f"acct:%{name}@{server}"
    try:
        webfinger_data = get_request(f"https://{server}/.well-known/webfinger", params={'resource': resource})
    except httpx.HTTPError:
        sleep(randint(3, 10))
        try:
            webfinger_data = get_request(f"https://{server}/.well-known/webfinger", params={'resource': resource})
        except httpx.HTTPError:
            return None

    if webfinger_data.status_code == 200:

        webfinger_json = webfinger_data.json()
        webfinger_data.close()
        for links in webfinger_json.get('links', []):
            if links.get('rel') == 'self':  # this contains the URL of the activitypub profile
                type = links.get('type', 'application/activity+json')
                # retrieve the activitypub profile
                blocklist_data = get_request(links['href'], headers={'Accept': type})
                if blocklist_data.status_code == 200:
                    blocklist_json = blocklist_data.json()
                    blocklist_data.close()
                    if blocklist_json.get('type') == 'Blocklist':
                        return activitypub_util.actor_json_to_model(blocklist_json, name, server)
    return None


def blocklist_members_for_edit(blocklist_id: int) -> str:
    """The contents of the 'members' textarea when editing or copying a blocklist. An account this domain hides (an
    onion account, off the onion) is not named in it: it stays on the list when the box is saved
    (blocklist_members_hidden_here), and a copy made here goes without it (owner ruling 2026-11-30)."""
    return_value = []
    for user in db.session.query(User).join(BlocklistItem, BlocklistItem.user_id == User.id).\
            filter(BlocklistItem.blocklist_id == blocklist_id).all():
        if not hidden_here(user, True):
            return_value.append(actor_handle(user))   # a local account by `name@domain` for its own domain
    return "\n".join(sorted(return_value, key=str.lower))


def blocklist_members_hidden_here(blocklist_id: int) -> set[int]:
    """The ids of the accounts on the list that this domain hides, which the members box leaves out."""
    return {user.id for user in db.session.query(User).join(BlocklistItem, BlocklistItem.user_id == User.id).
            filter(BlocklistItem.blocklist_id == blocklist_id).all() if hidden_here(user, True)}


def resolve_blocklist_member(line: str) -> User | None:
    """Turn one line of the 'members' textarea into a User. Accepts name, @name, name@server.tld, @name@server.tld
    or https://server.tld/u/name"""

    line = line.strip()
    if not line:
        return None
    if line.startswith('https://') or line.startswith('http://'):
        actor = activitypub_util.find_actor_or_create(line)
        return actor if isinstance(actor, User) else None

    line = line.lstrip('@')
    local = split_local_name(line)   # a bare name on this storefront's domain, name@host on the hosted domain host names
    if local is None:
        if '@' not in line:
            return None
        actor = activitypub_util.find_actor_or_create(line)
        return actor if isinstance(actor, User) else None
    user = db.session.query(User).filter(local_named(User, *local), User.deleted == False).first()
    # an account hidden here (an onion one, off the onion) is answered as one nobody holds: the line stays unresolved
    return None if user is None or hidden_here(user, True) else user


def form_members_to_ids(form_members: str) -> Tuple[Set[int], List[str]]:
    """Returns the ids of the accounts in the 'members' textarea, and the lines that could not be found"""
    result = set()
    unresolved = []
    for line in (form_members or '').strip().split('\n'):
        line = line.strip()
        if not line:
            continue
        user = resolve_blocklist_member(line)
        if user:
            result.add(user.id)
        else:
            unresolved.append(line)
    return result, unresolved
