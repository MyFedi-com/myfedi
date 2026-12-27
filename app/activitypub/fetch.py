"""Fetching one ActivityPub object from its own server, signed when it asks for that."""
import httpx
import re
import time
from flask import current_app, json
from typing import Tuple, Union

from app.activitypub.signature import signed_get_capped
from app.constants import AP_FETCH_ACCEPT
from app.federation_urls import instance_actor_signing, MissingInstanceKey
from app.storefront import acting_domain, is_hosted_uri
from app.utils import get_request_capped
from app.capped_fetch import FETCH_MAX_BYTES


# The largest object document fetch_object_capped reads (both fetches, unsigned and signed). Mastodon caps the JSON
# it fetches at 1 MB too; an AP object is a few kilobytes.
OBJECT_MAX_BYTES = FETCH_MAX_BYTES


def _not_json_answer(body: bytes) -> str:
    """What a body that is not JSON looks like, for the incoming-activity log: a web page (by its title, which tells a
    bot check from a post that is gone), nothing, or so many bytes. The title is the peer's: the first 100 printable
    characters of it, since PostgreSQL refuses a NUL."""
    start = body[:20000].removeprefix(b'\xef\xbb\xbf').lstrip()
    if not start:
        return 'an empty body'
    if not start.startswith(b'<'):
        return f'{len(body)} bytes of something else'
    title = re.search(rb'<title(?:\s[^<>]{0,200})?>([^<]{0,1000})', start, re.IGNORECASE)
    words = ' '.join(title.group(1).decode('utf-8', 'replace').split()) if title else ''
    shown = ''.join(character for character in words if character.isprintable())[:100]
    return f'a web page titled "{shown}"' if shown else 'a web page without a title'


def fetch_object_capped(uri: str, retry_delay: float = 0) -> Tuple[Union[dict, None], Union[str, None]]:
    """GET the ActivityPub object at `uri`: unsigned first, then signed (signed_get_capped) when the origin answers
    401. Every attempt goes through get_request_capped -- at most OBJECT_MAX_BYTES of body, a wall-clock deadline,
    no redirects -- so a hostile origin cannot pin the process with a huge or slow-drip body.

    Returns `(object, None)` when the answering fetch was a 200 whose body is a JSON object, and `(None, reason)`
    otherwise; a signed non-200 is refused, its body never parsed. With retry_delay, a transport error on either
    fetch sleeps that long and tries that fetch once more (remote_object_to_json's long-standing retry); without it,
    no fetch is retried and nothing sleeps (verify_object_from_source, R-NORETRY). An object on one of our own
    domains is never fetched over HTTP (plan C4): `(None, 'hosted domain')`."""
    if is_hosted_uri(uri):
        current_app.logger.info(f'hosted domain, not fetched: {uri}')
        return None, 'hosted domain'

    def attempt(fetch):
        try:
            return fetch()
        except httpx.HTTPError:
            if not retry_delay:
                raise
            time.sleep(retry_delay)
            return fetch()

    try:
        status, body = attempt(lambda: get_request_capped(uri, OBJECT_MAX_BYTES,
                                                          headers={'Accept': AP_FETCH_ACCEPT}))
    except httpx.HTTPError:
        return None, 'the object could not be fetched'
    prefix = 'the object'
    if status == 401:
        try:
            private_key, key_id = instance_actor_signing(acting_domain())
        except MissingInstanceKey:
            return None, 'the object needs a signed fetch and there is no instance key to sign it'
        try:
            status, body = attempt(lambda: signed_get_capped(uri, private_key, key_id, OBJECT_MAX_BYTES))
        except httpx.HTTPError:
            return None, 'the object could not be fetched with a signed request'
        prefix = 'the signed object'
    if status != 200:
        return None, f'{prefix} fetch returned HTTP {status}'
    if body is None:
        return None, f'{prefix} response was over the size or time limit'
    try:
        object = json.loads(body)
    except (ValueError, RecursionError):   # JSONDecodeError, UnicodeDecodeError; RecursionError: deep nesting
        return None, f'{prefix} response was not JSON: {uri[:500]} answered with {_not_json_answer(body)}'
    if not isinstance(object, dict):
        return None, 'the fetched object is not a JSON object'
    return object, None


def remote_object_to_json(uri, retry_delay: float = 3):
    """The ActivityPub object at `uri` as a dict, or None (fetch_object_capped; a transport error is retried once
    after retry_delay seconds). A request path passes retry_delay=0: one attempt, no sleep (D738/D775)."""
    return fetch_object_capped(uri, retry_delay=retry_delay)[0]
