"""Compares and reads the ids in a peer's ActivityPub JSON."""
from __future__ import annotations

from typing import Union, List
from urllib.parse import urlparse, urlsplit

from flask import json


def authority_of(url_string: str) -> str:
    """host_of's twin that keeps the port: the lowercased `host[:port]` of a URL, userinfo dropped, or '' when it has
    no host or urlparse refuses it (a port out of range included). An IP-literal host (IPv6 or IPvFuture) is
    bracketed again.

    A server reached on a port other than the default is a different server, and a handle names it with the port
    (`name@host:port`): ap_domain, find_instance_id and extract_domain_and_actor all keep it. host_of's host-only
    answer is right for comparing who owns an id (D21/D32), not for asking a server or naming it."""
    try:
        parsed = urlparse(url_string)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return ''
    if not host:
        return ''
    if '[' in parsed.netloc.rpartition('@')[2]:   # urlparse's own test; IPvFuture has no ':' to tell it by
        host = f'[{host}]'
    return f'{host}:{port}' if port is not None else host


def comparable_authority(url_string: str) -> str:
    """The authority of a URL as an origin compares it (RFC 6454): authority_of's `host[:port]` with the scheme's
    default port dropped, so `https://h:443` is `https://h`, while `h:8443` stays another server, and an
    internationalised host in its A-label form (RFC 5891), so `bücher.example` and `xn--bcher-kva.example` are one
    host. '' as authority_of's. The scheme itself is not compared, as host_of never compared it."""
    authority = authority_of(url_string)
    if not authority:
        return ''
    host, port = authority, None
    if not authority.endswith(']') and ':' in authority:
        host, _, port = authority.rpartition(':')
    if port is not None and (urlparse(url_string).scheme.lower(), port) in (('https', '443'), ('http', '80')):
        port = None
    try:
        host = host.encode('idna').decode('ascii')
    except UnicodeError:   # a label the IDNA codec refuses (too long, empty) stays as the peer wrote it
        pass
    return f'{host}:{port}' if port is not None else host


def names_actor(candidate, actor) -> bool:
    """Whether `candidate`, an id taken from a peer's document, names `actor`.

    Compared the way actor ids are stored and looked up everywhere else (actor_json_to_model stores
    `id.lower()`, find_actor_by_url strips and lowercases): stripped and lowercased, against the lowercased
    `ap_profile_id`. A missing actor, a non-string or an actor with no `ap_profile_id` names nothing
    (interop C1 item 2)."""
    if actor is None or not isinstance(candidate, str) or not actor.ap_profile_id:
        return False
    return candidate.strip().lower() == actor.ap_profile_id.lower()


def _id_of(value) -> str:
    """The id an activity field names: the string itself, or a dict's string 'id'; '' for anything else."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get('id'), str):
        return value['id']
    return ''


def _attributed_ids(attributed_to) -> List[str]:
    """Every actor id an object's attributedTo names: a string, a dict's string 'id', or either as a list member."""
    members = attributed_to if isinstance(attributed_to, list) else [attributed_to]
    return [actor_id for actor_id in (_id_of(member) for member in members) if actor_id]


def _same_id(one: str, other: str) -> bool:
    """Whether two ids name the same object: scheme and host compared without case (RFC 3986 section 6.2.2.1), the
    rest exactly, since an origin's paths may be case-sensitive (final review M6). An id with no host, or one
    urlsplit refuses, names nothing."""
    try:
        one_parts, other_parts = urlsplit(one), urlsplit(other)
    except ValueError:
        return False
    return bool(one_parts.netloc) and \
        (one_parts.scheme.lower(), one_parts.netloc.lower()) == (other_parts.scheme.lower(), other_parts.netloc.lower()) and \
        one_parts[2:] == other_parts[2:]


def _is_tombstone(body: Union[bytes, None], object_id: str) -> bool:
    """True when `body` is a Tombstone for `object_id` itself (_same_id). A Group is asked at the id as its origin
    served it, not the lowercased one stored here (interop C1 item 10, final review M6)."""
    try:
        document = json.loads(body) if body else None
    except (ValueError, RecursionError):   # JSONDecodeError, UnicodeDecodeError; RecursionError: deep nesting
        return False
    return isinstance(document, dict) and document.get('type') == 'Tombstone' and \
        _same_id(_id_of(document.get('id')), object_id)


def _https_origin(url) -> tuple | None:
    """(host, port) of an https URL, the default port spelled out; None for any other URL or one that does not parse."""
    try:
        parts = urlsplit(url)
        port = parts.port or 443
    except ValueError:      # an unparseable netloc or a port out of range
        return None
    if parts.scheme.lower() != 'https' or not parts.hostname:
        return None
    return parts.hostname, port
