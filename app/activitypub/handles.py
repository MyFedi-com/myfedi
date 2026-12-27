"""Resolves the @name@server handle an actor is known by, through WebFinger."""
from __future__ import annotations

import re
import urllib.parse

import httpx
from flask import current_app, json

from app.activitypub.fetch import fetch_object_capped
from app.activitypub.ids import authority_of
from app.activitypub.objects import host_of
from app.capped_fetch import FETCH_MAX_BYTES
from app.constants import AP_MEDIA_TYPE
from app.storefront import is_hosted_uri
from app.utils import get_request_capped, get_setting, instance_allowed, instance_banned


# A handle's name part in preferredUsername: letters and digits of any script (Lemmy allows non-Latin ones), '_', '.'
# and '-' (PeerTube, Friendica). No URL or handle syntax, whitespace or control characters, as the name goes into a
# lookup URL, a log line and the stored handle (C1 item 9).
WEBFINGER_NAME_RE = re.compile(r'[\w.\-]+')

# The width of ap_id on User, Community and Feed, which stores name@host.
HANDLE_MAX = 255


def webfinger_self_href(address: str, server: str) -> str | None:
    """The href of the first ActivityPub `self` link `acct:address@server` resolves to, or None (C1 item 9). One
    capped GET with a deadline, no redirects and no retry, as it runs on request and inbox paths (D738/D775).
    """
    resource = urllib.parse.quote(f'acct:{address}@{server}', safe=':@')
    try:
        status, body = get_request_capped(f'https://{server}/.well-known/webfinger?resource={resource}',
                                          FETCH_MAX_BYTES)
    except httpx.HTTPError:
        return None
    if status != 200 or body is None:
        return None
    try:
        document = json.loads(body)
    except ValueError:
        return None
    links = document.get('links') if isinstance(document, dict) else None
    for link in links if isinstance(links, list) else ():
        if isinstance(link, dict) and link.get('rel') == 'self' and isinstance(link.get('href'), str) and \
                is_activitypub_link_type(link.get('type')):
            return link['href']
    return None


def is_activitypub_link_type(value) -> bool:
    """Whether a JRD link's `type` names an ActivityPub document: `application/activity+json`, or
    `application/ld+json` with the ActivityStreams profile, as Mastodon requires of a `self` link.
    """
    if not isinstance(value, str):
        return False
    media_type, _, parameters = value.partition(';')
    media_type = media_type.strip().lower()
    return media_type == AP_MEDIA_TYPE or \
        (media_type == 'application/ld+json' and 'https://www.w3.org/ns/activitystreams' in parameters)


def _federates_with(host: str) -> bool:
    """validate_remote_actor's instance gate, for a host that gate never saw: the allowlist when it is on, else the
    ban list."""
    if get_setting('use_allowlist', False):
        return instance_allowed(host)
    return not instance_banned(host)


def webfinger_self_link_allowed(href, address: str, server: str) -> bool:
    """Whether a resolver may fetch the self link `address@server`'s WebFinger answered with (C1 residual R1 item 2).

    The caller gated only `server`. A link on another host is fetched only when that host passes the same instance
    gate (_federates_with), so an alias cannot make this instance ask a banned one for anything. A link without a
    host, or on one of our own domains (plan C4), is never fetched. A refusal is logged.
    """
    if is_hosted_uri(href):
        current_app.logger.info(f'WebFinger self link {href!r} of {address}@{server} refused: hosted domain')
        return False
    host = host_of(href) if isinstance(href, str) else ''
    if host and (host == host_of(f'//{server}') or _federates_with(host)):
        return True
    current_app.logger.warning(f'WebFinger self link {href!r} of {address}@{server} refused: '
                               f'{host or "no host"} is not an instance this one federates with')
    return False


def _same_actor_id(one: str, other: str) -> bool:
    """canonical_handle's one id comparison, for both the reverse lookup's href and the refetched origin's id:
    stripped and lowercased, as names_actor compares and as ap_profile_id is stored."""
    return one.strip().lower() == other.strip().lower()


def canonical_handle(actor_json, address: str, server: str, prefix: str = '') -> tuple[str, str, dict] | None:
    """The (address, server, actor document) to store a WebFinger-resolved actor as, or None to refuse it (C1 item 9,
    spec Amendment A). Callers must store the document this returns, never their own.

    The document names its own handle: preferredUsername @ the host of its id. When that is the handle looked up,
    nothing changes. Otherwise a WebFinger lookup of that canonical handle, on the id's own server, must resolve to
    the same actor id, and the actor is stored under the canonical handle, port included. A mismatch is refused and
    logged. `prefix` goes on the name in the reverse lookup only: '~' for a feed.

    The caller gated only the looked-up host, so a different canonical host passes the instance gate before it is
    asked anything. The reverse lookup proves the handle names the id, not that the looked-up server's document is
    genuine (it may carry its own publicKey), so in that case the actor is refetched from its id and only that
    document is returned.

    A document without a string preferredUsername and id is passed through: actor_json_to_model refuses it (D1372).
    """
    actor_id = actor_json.get('id') if isinstance(actor_json, dict) else None
    name = actor_json.get('preferredUsername') if isinstance(actor_json, dict) else None
    if not (isinstance(name, str) and name and isinstance(actor_id, str) and actor_id):
        return address, server, actor_json
    name = name.strip()   # stripped as actor_name_from_ap stores it
    id_host = host_of(actor_id)
    id_server = authority_of(actor_id)   # the id's server, port kept: asked and stored, never only compared
    if not id_host or not WEBFINGER_NAME_RE.fullmatch(name) or len(f'{prefix}{name}@{id_server}') > HANDLE_MAX:
        current_app.logger.warning(f'WebFinger reverse check refused {address}@{server}: '
                                   f'preferredUsername {name!r} or id {actor_id!r} is unusable')
        return None
    same_host = id_host == host_of(f'//{server}')
    if same_host and name.lower() == address.lower():
        return address, server, actor_json
    if not _federates_with(id_host):
        current_app.logger.warning(f'WebFinger reverse check refused {address}@{server}: '
                                   f'{id_host} is not an instance this one federates with')
        return None
    href = webfinger_self_href(f'{prefix}{name}', id_server)
    if href is None or not _same_actor_id(href, actor_id):
        current_app.logger.warning(f'WebFinger reverse check refused {address}@{server}: '
                                   f'{prefix}{name}@{id_server} does not resolve to {actor_id!r}')
        return None
    if same_host:
        return name.lower(), id_server, actor_json
    origin, reason = fetch_object_capped(actor_id)
    if origin is None:
        current_app.logger.warning(f'WebFinger reverse check refused {address}@{server}: '
                                   f'refetching {actor_id!r} from its own host failed: {reason}')
        return None
    origin_id = origin.get('id')
    if not isinstance(origin_id, str) or not _same_actor_id(origin_id, actor_id) \
            or origin.get('type') != actor_json.get('type'):
        current_app.logger.warning(f'WebFinger reverse check refused {address}@{server}: '
                                   f'{actor_id!r} answered as {origin_id!r} of type {origin.get("type")!r}')
        return None
    # The handle stored is the one the stored document states: read from the origin, never from the alias copy
    origin_name = origin.get('preferredUsername')
    origin_name = origin_name.strip() if isinstance(origin_name, str) else ''
    if origin_name.lower() != name.lower():
        current_app.logger.warning(f'WebFinger reverse check refused {address}@{server}: '
                                   f'{actor_id!r} names itself {origin.get("preferredUsername")!r}, not {name!r}')
        return None
    return origin_name.lower(), id_server, origin
