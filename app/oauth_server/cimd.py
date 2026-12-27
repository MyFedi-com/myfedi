"""Client ID Metadata Documents (draft-ietf-oauth-client-id-metadata-document-03): a client whose client_id is an https
URL, whose registration is the JSON document served there. A valid document becomes an OAuthApp row with no secret,
fetched again once it is due (a due copy stands in while it cannot be fetched). Such an app gets codes and access tokens
as any other does, but no refresh token.
"""
import json
import re
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
from authlib.oauth2 import OAuth2Error
from flask import current_app
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import OAuthApp
from app.oauth_scopes import parse_scope
from app.oauth_server.registration import Invalid, redirect_uris, website
from app.storefront import is_hosted_uri
from app.utils import get_request, is_invalid_get_request_uri, utcnow
from app.capped_fetch import RequestNotSendable, ResponseTooLarge

PREFIX = 'https://'
URL_MAX = 2000
MAX_BYTES = 5 * 1024   # the draft's §10.11
KEEP_MIN = timedelta(minutes=5)
KEEP_MAX = timedelta(hours=24)
NAME_MAX = 255
SECRET_METHODS = frozenset(('client_secret_basic', 'client_secret_post', 'client_secret_jwt'))
_MAX_AGE = re.compile(r'(?:^|,)\s*max-age\s*=\s*"?(\d+)"?\s*(?:,|$)', re.IGNORECASE)
_NOT_KEPT = re.compile(r'(?:^|,)\s*(?:no-store|no-cache)\s*(?:[,=]|$)', re.IGNORECASE)


class TemporarilyUnavailable(OAuth2Error):
    """A client's document could not be fetched just now, and no copy of it is kept (draft §6.1): 503."""
    error = 'temporarily_unavailable'
    description = "The app's description could not be fetched just now. Please try again in a few minutes."
    status_code = 503


class _Transient(Exception):
    """A fetch that failed in a way worth trying again. `client` falls back to a kept copy."""


def is_url(client_id) -> bool:
    """Whether a client_id names a metadata document rather than an app registered here."""
    return isinstance(client_id, str) and client_id.startswith(PREFIX)


def valid_url(client_id: str) -> bool:
    """A Client Identifier URL as draft §3 has it, ASCII only so no host on the consent page passes for another, and on
    no domain this server hosts (§10.1: the consent page would name one of ours). Never normalised."""
    if len(client_id) > URL_MAX or not client_id.isascii() or any(
            character.isspace() or ord(character) < 0x20 or ord(character) == 0x7f for character in client_id):
        return False
    try:
        parts = urlsplit(client_id)
        hostname = parts.hostname
    except ValueError:
        return False
    if not hostname or '@' in parts.netloc or '#' in client_id or parts.path in ('', '/'):
        return False
    if any(segment in ('.', '..') for segment in parts.path.split('/')):
        return False
    return not is_hosted_uri(client_id)


def client(client_id: str) -> OAuthApp | None:
    """The client `client_id` names: its kept copy while that is not due, else fetched and checked again. None when
    it is not a valid client (Authlib answers invalid_client); TemporarilyUnavailable when it cannot be fetched now
    and no copy is kept. A transient failure falls back to a copy already kept, even a due one."""
    if not valid_url(client_id):
        return None
    kept = OAuthApp.query.filter_by(client_id=client_id).first()
    if kept is not None and kept.metadata_until is not None and kept.metadata_until > utcnow():
        return kept
    try:
        document, keep_for = _fetched(client_id)
        fields = _checked(client_id, document)
    except _Transient as reason:
        current_app.logger.info(f'client metadata document not fetched just now, {client_id}: {reason}')
        if kept is not None:
            return kept
        raise TemporarilyUnavailable() from None
    except Invalid as reason:
        current_app.logger.info(f'client metadata document refused, {client_id}: {reason}')
        return None
    return _stored(client_id, kept, fields, utcnow() + keep_for)


def _fetched(client_id: str) -> tuple[dict, timedelta]:
    """The document at `client_id` and how long to keep it. _Transient for a failure worth trying again (a network
    error, a timeout, 429 or 5xx); Invalid for any other refusal."""
    if is_invalid_get_request_uri(client_id):   # The SSRF guard (draft §10.7), asked first so its refusal is final
        raise Invalid('not a fetchable address')
    try:
        response = get_request(client_id, headers={'Accept': 'application/json'}, max_bytes=MAX_BYTES)
    except RequestNotSendable as error:
        raise Invalid(str(error)) from None
    except ResponseTooLarge as error:   # Over the cap is final; still arriving at the deadline is a timeout
        if 'seconds' not in str(error):
            raise Invalid(str(error)) from None
        raise _Transient(str(error)) from None
    except httpx.HTTPError as error:
        raise _Transient(str(error) or type(error).__name__) from None
    status = response.status_code
    if status == 429 or status >= 500:
        raise _Transient(f'HTTP {status}')
    if status != 200:
        raise Invalid(f'HTTP {status}')
    try:
        document = json.loads(response.content)
    except ValueError:
        raise Invalid('not JSON') from None
    if not isinstance(document, dict):
        raise Invalid('not a JSON object')
    return document, keep_for(response.headers.get('Cache-Control'))


def keep_for(cache_control: str | None) -> timedelta:
    """Its max-age, within KEEP_MIN and KEEP_MAX; KEEP_MIN with none, or with no-cache or no-store (draft §6.2)."""
    header = cache_control or ''
    found = _MAX_AGE.search(header)
    if found is None or _NOT_KEPT.search(header):
        return KEEP_MIN
    return min(max(timedelta(seconds=int(found.group(1))), KEEP_MIN), KEEP_MAX)


def _strings(document: dict, name: str, default: list[str]) -> list[str]:
    """The document's list of strings `name`, or `default` when it has none; Invalid for anything else."""
    value = document.get(name, default)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise Invalid(f'{name} must be a list of strings')
    return value


def _auth_methods(document: dict) -> list[str]:
    """Draft §5: the plural list, else the singular, else none."""
    plural = 'token_endpoint_auth_methods_supported' in document
    single = document.get('token_endpoint_auth_method')
    if single is not None and not isinstance(single, str):
        raise Invalid('token_endpoint_auth_method must be a string')
    methods = _strings(document, 'token_endpoint_auth_methods_supported', []) if plural else \
        [single] if single is not None else ['none']
    if plural and single is not None and single not in methods:
        raise Invalid('token_endpoint_auth_method is not among token_endpoint_auth_methods_supported')
    return methods


def _checked(client_id: str, document: dict) -> dict:
    """The OAuthApp fields `document` gives, or Invalid (draft §4, §4.1, §5, §6)."""
    if document.get('client_id') != client_id:
        raise Invalid('client_id does not match the URL')
    if 'client_secret' in document or 'client_secret_expires_at' in document:
        raise Invalid('a client secret in a public document')
    if 'jwks' in document and 'jwks_uri' in document:
        raise Invalid('both jwks and jwks_uri')
    methods = _auth_methods(document)
    if SECRET_METHODS.intersection(methods):
        raise Invalid('a shared-secret authentication method')
    if 'none' not in methods:
        raise Invalid('no authentication method supported here (none)')
    if 'authorization_code' not in _strings(document, 'grant_types', ['authorization_code']):
        raise Invalid('grant_types without authorization_code')
    if 'code' not in _strings(document, 'response_types', ['code']):
        raise Invalid('response_types without code')
    if not isinstance(document.get('redirect_uris'), list):
        raise Invalid('redirect_uris must be a list')
    uris = redirect_uris(document['redirect_uris'])
    name = document.get('client_name')
    name = name.strip() if isinstance(name, str) else ''
    if len(name) > NAME_MAX:
        raise Invalid('client_name is too long')
    scope = document.get('scope')
    if scope is not None and not isinstance(scope, str):
        raise Invalid('scope must be a string')
    try:
        scope = parse_scope(scope)
    except ValueError as unknown:
        raise Invalid(str(unknown)) from None
    return {'name': name or urlsplit(client_id).hostname, 'website': website(document.get('client_uri')),
            'redirect_uris': '\n'.join(uris), 'scope': scope}


def _stored(client_id: str, kept: OAuthApp | None, fields: dict, until) -> OAuthApp:
    """The row for `client_id`, made or brought up to date. Of two first fetches at once, the second takes the row the
    first made.
    """
    row = kept or OAuthApp(client_id=client_id, client_secret_hash='')
    for name, value in fields.items():
        setattr(row, name, value)
    row.metadata_until = until
    db.session.add(row)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return OAuthApp.query.filter_by(client_id=client_id).one()
    return row
