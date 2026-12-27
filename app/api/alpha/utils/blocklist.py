from types import SimpleNamespace

from flask import current_app, g
from slugify import slugify
from sqlalchemy import desc, or_

from app.extensions import db
from app.api.alpha.views import blocklist_view
from app.blocklist.util import apply_blocklist_url_rules
from app.constants import *
from app.local_only import hidden_here, without_hidden_here
from app.models import User, Blocklist, BlocklistMember
import app.shared.blocklist as shared_blocklist   # a module: app.shared.blocklist reaches this one through app.activitypub
from app.utils import authorise_api_user


def _blocklist_here(blocklist_id, signed_in: bool) -> Blocklist | None:
    """The blocklist `blocklist_id` names, or None: for an id nobody holds, one that is no whole number, and one whose
    owner this storefront hides from the reader (a local-only account's), alike, so an id tells a caller nothing."""
    try:
        blocklist_id = int(blocklist_id)
    except (TypeError, ValueError):
        return None
    if not 0 < blocklist_id < 2 ** 31:
        return None
    blocklist = db.session.get(Blocklist, blocklist_id)
    if blocklist is None or _owner_hidden(blocklist, signed_in):
        return None
    return blocklist


def _owner_hidden(blocklist: Blocklist, signed_in: bool) -> bool:
    """Whether this storefront hides the blocklist's owner from the reader. A blocklist with no owner is not hidden."""
    owner = db.session.get(User, blocklist.user_id) if blocklist.user_id else None
    return owner is not None and hidden_here(owner, signed_in)


def _subscribed_blocklist_ids(user_id) -> list:
    if not user_id:
        return []
    return [bm.blocklist_id for bm in db.session.query(BlocklistMember).filter_by(user_id=user_id)]


def get_blocklist_list(auth, data, user_id=None) -> dict:
    mine_only = data['mine_only'] if 'mine_only' in data else False
    subscribed_only = data['subscribed_only'] if 'subscribed_only' in data else False
    include_blocked = data['include_blocked'] if 'include_blocked' in data else False
    page = int(data['page']) if 'page' in data else 1
    limit = min(int(data['limit']) if 'limit' in data else 50, current_app.config['PAGE_LENGTH'])

    if auth:
        user_id = authorise_api_user(auth)
        g.user = db.session.get(User, user_id)

    if (mine_only or subscribed_only) and not user_id:
        raise Exception('incorrect_login')

    subscribed = _subscribed_blocklist_ids(user_id)

    shown_owners = without_hidden_here(db.session.query(User.id), User, user_id is not None)
    blocklists = Blocklist.query.filter(or_(Blocklist.user_id.is_(None), Blocklist.user_id.in_(shown_owners)))
    if mine_only:
        blocklists = blocklists.filter(Blocklist.user_id == user_id)
    if subscribed_only:
        blocklists = blocklists.filter(Blocklist.id.in_(subscribed))
    blocklists = blocklists.order_by(desc(Blocklist.subscriptions_count), Blocklist.title).\
        paginate(page=page, per_page=limit, error_out=False)

    return {
        "blocklists": [blocklist_view(blocklist, user_id=user_id, subscribed=subscribed, include_blocked=include_blocked)
                       for blocklist in blocklists.items],
        "next_page": str(blocklists.next_num) if blocklists.next_num else None
    }


def get_blocklist(auth, data, user_id=None) -> dict:
    id = data['id'] if 'id' in data else False
    name = data['name'] if 'name' in data else ''

    if auth:
        user_id = authorise_api_user(auth)
        g.user = db.session.get(User, user_id)

    if id:
        blocklist = _blocklist_here(id, user_id is not None)
    elif name and '@' in name:
        parts = name.lstrip('%').split('@')
        blocklist = Blocklist.query.filter(Blocklist.machine_name == parts[0].lower(),
                                           Blocklist.ap_domain == parts[1].lower()).first()
        if blocklist is not None and _owner_hidden(blocklist, user_id is not None):
            blocklist = None
    else:
        raise Exception('invalid_request')

    if blocklist is None:
        raise Exception('blocklist_not_found')

    return blocklist_view(blocklist, user_id=user_id, subscribed=_subscribed_blocklist_ids(user_id), include_blocked=True)


def post_blocklist_follow(auth, data):
    blocklist_id = data['blocklist_id']
    follow = data['follow']

    user = authorise_api_user(auth, return_type='model')
    blocklist = _blocklist_here(blocklist_id, True)
    if not blocklist:
        raise Exception('blocklist_not_found')

    membership = blocklist.subscribed(user.id)
    if follow:
        if membership == SUBSCRIPTION_NONMEMBER:
            shared_blocklist.join_blocklist(blocklist, SRC_API, auth)
    else:
        if membership in (SUBSCRIPTION_MEMBER, SUBSCRIPTION_PENDING):
            shared_blocklist.leave_blocklist(blocklist, SRC_API, auth)
        elif membership == SUBSCRIPTION_OWNER:
            raise Exception('cannot_leave_own_blocklist')

    return blocklist


def post_blocklist(auth, data):
    user = authorise_api_user(auth, return_type='model')
    if user.banned:
        raise Exception('incorrect_login')

    url = SimpleNamespace(data=slugify(data['name'].strip(), separator='_').lower(), errors=[])
    if not apply_blocklist_url_rules(url):
        raise Exception(str(url.errors[0]))

    input_data = {'url': url.data, 'title': data['title'],
                  'description': data['description'] if 'description' in data else '',
                  'members': data['members'] if 'members' in data else ''}

    blocklist, unresolved = shared_blocklist.make_blocklist(input_data, SRC_API, auth)

    result = get_blocklist(auth, {'id': blocklist.id})
    result['unresolved_members'] = unresolved
    return result


def put_blocklist(auth, data):
    blocklist_id = data['blocklist_id']
    user = authorise_api_user(auth, return_type='model')
    blocklist = _blocklist_here(blocklist_id, True)
    # someone else's list is answered as one nobody holds, as post_blocklist_delete answers it
    if not blocklist or not blocklist.is_local() or (blocklist.user_id != user.id and not user.is_admin()):
        raise Exception('blocklist_not_found')

    input_data = {'title': data['title'] if 'title' in data else blocklist.title,
                  'description': data['description'] if 'description' in data else (blocklist.description or ''),
                  'members': data['members'] if 'members' in data else None}   # None = leave the accounts unchanged

    unresolved = shared_blocklist.edit_blocklist(input_data, blocklist, SRC_API, auth)

    result = get_blocklist(auth, {'id': blocklist_id})
    result['unresolved_members'] = unresolved
    return result


def post_blocklist_delete(auth, data):
    blocklist_id = data['blocklist_id']
    deleted = data['deleted']

    user = authorise_api_user(auth, return_type='model')
    blocklist = _blocklist_here(blocklist_id, True)
    if not blocklist or not blocklist.is_local() or (blocklist.user_id != user.id and not user.is_admin()):
        raise Exception('blocklist_not_found')

    # Capture view before deletion since delete_blocklist removes the record
    blocklist_json = get_blocklist(auth, {'id': blocklist_id})

    if deleted:
        shared_blocklist.delete_blocklist(blocklist, SRC_API, auth)

    return blocklist_json
