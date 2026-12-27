"""Bluesky, by atproto OAuth.

PieFed is a confidential atproto OAuth client: its client id is the address of its metadata document, one for each
hosted domain, it signs a client assertion with the domain's own key or BLUESKY_OAUTH_KEY (an ES256 JWK), and every
token is DPoP-bound to a key made for that one connection. The flow: handle or server -> DID -> PDS -> its authorization
server, PAR, the member signs in there, the code for tokens; then createRecord / deleteRecord on the PDS with the access
token.

This is the OAuth variant of a Bluesky connection: OAuthSession is its app.atproto Session, and what a post becomes is
app.atproto.records', by its community: a microblog post goes whole and is ticked on the post form; a post elsewhere
goes as a card linking back, ticked only when the member asks.
"""
import hashlib
import json
import secrets
import time
from base64 import urlsafe_b64encode
from functools import lru_cache
from urllib.parse import urlencode, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from flask import current_app
from flask_babel import _, lazy_gettext as _l
from jwt.algorithms import ECAlgorithm

from app import storefront
from app.atproto import Session, records
from app.atproto.resolve import DEFAULT_SERVER, DOCUMENT_BYTES, HANDLE, did_document, handle_of, json_of, \
    pds_of, resolve_handle
from app.connections import Account, AuthFailed, Permanent, Progress, Sent, Service, ServiceError, register
from app.connections import bluesky_hosted as hosted
from app.connections.apps import context_domain, current
from app.connections.http import check, fetch

NOTIFY_SCOPE = 'rpc:app.bsky.notification.listNotifications?aud=*'   # so that replies to copies come back
SCOPE = f'atproto repo:app.bsky.feed.post?action=create&action=delete blob:*/* {NOTIFY_SCOPE}'
# an identity also likes, reposts, follows and blocks; never its profile, the member's own
IDENTITY_REPOS = ('app.bsky.feed.like', 'app.bsky.feed.repost', 'app.bsky.graph.follow', 'app.bsky.graph.block')
IDENTITY_SCOPE = SCOPE + ''.join(f' repo:{nsid}?action=create&action=delete' for nsid in IDENTITY_REPOS)
VIDEO_CHUNK = 1 << 20
UPLOAD_SECONDS = 120   # seconds: a call may carry a picture up
_nonces: dict[str, str] = {}   # each server's last DPoP nonce: a stale one costs one retry



@lru_cache(maxsize=4)
def _client_key(serialized: str):
    """BLUESKY_OAUTH_KEY as a private key, or None when it is not an EC P-256 private JWK."""
    try:
        key = ECAlgorithm.from_jwk(serialized)
    except Exception:
        return None
    return key if hasattr(key, 'private_numbers') and key.curve.name == 'secp256r1' else None


def client_key():
    """The key the context domain's client signs with, or None when there is no valid one."""
    app = current('bluesky')
    return _client_key(app.get('key') or '') if app is not None else None


def public_jwk(key, kid: str | None = None) -> dict:
    """The public half of `key` as a JWK for signatures, which the JWKS document publishes."""
    jwk = json.loads(ECAlgorithm.to_jwk(key.public_key()))
    jwk.update({'use': 'sig', 'alg': 'ES256'})
    if kid:
        jwk['kid'] = kid
    return jwk


def key_id() -> str:
    """The client key's id: its public key's thumbprint, so a new key is a new id."""
    return _thumbprint(public_jwk(client_key()))


def key_id_of(serialized: str) -> str:
    """The thumbprint of a serialized private key (a domain's own Bluesky key)."""
    return _thumbprint(public_jwk(ECAlgorithm.from_jwk(serialized)))


def _thumbprint(jwk: dict) -> str:
    """A JWK's RFC 7638 thumbprint: its required members alone, in order and without spaces."""
    canonical = json.dumps({name: jwk[name] for name in ('crv', 'kty', 'x', 'y')}, separators=(',', ':'))
    return urlsafe_b64encode(hashlib.sha256(canonical.encode()).digest()).rstrip(b'=').decode()


def new_key_jwk() -> str:
    """A new private key, as BLUESKY_OAUTH_KEY takes it (`flask connections-bluesky-key`, a connection's DPoP key)."""
    return ECAlgorithm.to_jwk(ec.generate_private_key(ec.SECP256R1()))


def base_url() -> str:
    """The context domain's address: each domain is its own Bluesky client."""
    return storefront.domain_base_url(storefront.domain_by_id(context_domain()))


def client_id() -> str:
    """The context domain's client id, which is the address of its metadata document."""
    return f'{base_url()}/connections/bluesky/client-metadata.json'


def redirect_uri() -> str:
    """Where the sign-in server sends the member back to, on the context domain."""
    return f'{base_url()}/user/settings/connections/bluesky/callback'


def client_metadata() -> dict:
    """The document at `client_id`, which every sign-in server fetches. Its scope is the most any sign-in here asks
    for."""
    return {
        'client_id': client_id(),
        'client_name': storefront.domain_by_id(context_domain()).domain,
        'client_uri': base_url(),
        'application_type': 'web',
        'grant_types': ['authorization_code', 'refresh_token'],
        'response_types': ['code'],
        'redirect_uris': [redirect_uri()],
        'scope': IDENTITY_SCOPE,
        'dpop_bound_access_tokens': True,
        'token_endpoint_auth_method': 'private_key_jwt',
        'token_endpoint_auth_signing_alg': 'ES256',
        'jwks_uri': f'{base_url()}/connections/bluesky/jwks.json',
    }


def jwks() -> dict:
    """The document that says which key our client assertions are signed with."""
    return {'keys': [public_jwk(client_key(), key_id())]}


def _b64(data: bytes) -> str:
    """Base64url without padding, as JOSE writes it."""
    return urlsafe_b64encode(data).rstrip(b'=').decode()


def client_assertion(issuer: str) -> str:
    """A signed proof, good for a minute, that this is the client it says it is (private_key_jwt). `issuer` is the
    server it is for."""
    now = int(time.time())
    return jwt.encode({'iss': client_id(), 'sub': client_id(), 'aud': issuer, 'jti': secrets.token_urlsafe(16),
                       'iat': now, 'exp': now + 60}, client_key(), algorithm='ES256', headers={'kid': key_id()})


def dpop_proof(dpop_jwk: str, method: str, url: str, nonce: str | None, access_token: str | None = None) -> str:
    """The DPoP header for one request (RFC 9449): signed with the connection's own key, and bound to `access_token`
    when there is one."""
    key = ECAlgorithm.from_jwk(dpop_jwk)
    claims = {'jti': secrets.token_urlsafe(16), 'htm': method, 'htu': url.split('?')[0].split('#')[0],
              'iat': int(time.time())}
    if nonce:
        claims['nonce'] = nonce
    if access_token:
        claims['ath'] = _b64(hashlib.sha256(access_token.encode()).digest())
    public = json.loads(ECAlgorithm.to_jwk(key.public_key()))
    return jwt.encode(claims, key, algorithm='ES256', headers={'typ': 'dpop+jwt', 'jwk': public})


def _origin(url: str) -> str:
    """An address's scheme and host: what a DPoP nonce is kept by."""
    parts = urlsplit(url)
    return f'{parts.scheme}://{parts.netloc}'



def authorization_server(server: str) -> tuple[str, dict]:
    """The issuer and metadata of the authorization server for a PDS, or for an entryway named directly."""
    try:
        issuer = json_of(f'{server}/.well-known/oauth-protected-resource')['authorization_servers'][0]
    except (ServiceError, KeyError, IndexError, TypeError):
        issuer = server
    metadata = json_of(f'{issuer}/.well-known/oauth-authorization-server')
    if metadata.get('issuer') != issuer or not metadata.get('pushed_authorization_request_endpoint'):
        raise Permanent(_('%(server)s is not a Bluesky sign-in server.', server=issuer))
    return issuer, metadata



def _auth_post(url: str, issuer: str, dpop_jwk: str, form: dict):
    """One request to an authorization server (PAR, token or revoke), sent again once when it asks for a fresh DPoP
    nonce. An `invalid_grant` raises AuthFailed: the session is over."""
    for _attempt in range(2):
        fields = dict(form, client_id=client_id(),
                    client_assertion_type='urn:ietf:params:oauth:client-assertion-type:jwt-bearer',
                    client_assertion=client_assertion(issuer))
        response = fetch('POST', url, max_bytes=DOCUMENT_BYTES, data=fields, headers={
            'DPoP': dpop_proof(dpop_jwk, 'POST', url, _nonces.get(_origin(url)))})
        if 'DPoP-Nonce' in response.headers:
            _nonces[_origin(url)] = response.headers['DPoP-Nonce']
        error = _error_code(response)
        if response.status_code == 400 and error == 'use_dpop_nonce':
            continue
        if response.status_code == 400 and error == 'invalid_grant':
            raise AuthFailed(_('Bluesky ended this connection (%(error)s).', error=error))
        return check(response)
    return check(response)


def _error_code(response) -> str | None:
    """The OAuth error an answer names, or None."""
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get('error') if isinstance(body, dict) else None


def xrpc(tokens: dict, method: str, nsid: str, **kwargs):
    """One call to the member's PDS with their access token, sent again once when it asks for a fresh DPoP nonce.
    `stream` is a file to send as the body, from its start on each try."""
    url = f"{tokens['pds']}/xrpc/{nsid}"
    access = tokens['access_token']
    headers = kwargs.pop('headers', {})
    seconds = kwargs.pop('seconds', UPLOAD_SECONDS)
    stream = kwargs.pop('stream', None)
    for _attempt in range(2):
        if stream is not None:
            stream.seek(0)
            kwargs['content'] = iter(lambda: stream.read(VIDEO_CHUNK), b'')
        proof = dpop_proof(tokens['dpop_jwk'], method, url, _nonces.get(_origin(url)), access)
        response = fetch(method, url, seconds=seconds, headers={
            **headers, 'Authorization': f'DPoP {access}', 'DPoP': proof}, **kwargs)
        if 'DPoP-Nonce' in response.headers:
            _nonces[_origin(url)] = response.headers['DPoP-Nonce']
        if response.status_code == 401 and 'use_dpop_nonce' in response.headers.get('WWW-Authenticate', ''):
            continue
        return check(response)
    return check(response)


def identity_granted(granted: str) -> bool:
    """Whether a sign-in granted all an identity needs (IDENTITY_SCOPE)."""
    return set(IDENTITY_SCOPE.split()) <= set(granted.split())


class OAuthSession(Session):
    """An OAuth connection's tokens as an app.atproto Session: each call DPoP-bound (xrpc)."""

    def __init__(self, tokens: dict):
        self.tokens = tokens
        self.did = tokens['did']
        self.pds = tokens['pds']

    def xrpc(self, method: str, nsid: str, **kwargs):
        """One call as this account."""
        return xrpc(self.tokens, method, nsid, **kwargs)



class BlueskyService(Service):
    """Bluesky as a connected service, for a member's own account (`oauth`) and one hosted here (`hosted`, whose tokens
    go to bluesky_hosted). NSFW posts go with self-labels, and a copy cannot be edited, as Bluesky has no edits. A
    microblog post is always ticked, any other only when the member asks."""
    name = 'bluesky'
    label = 'Bluesky'
    takes_nsfw = True
    can_edit = False
    hint_label = _l('Your handle or server, for example alice.bsky.social')
    default_on = False
    ticks_microblog = True

    def configured(self) -> bool:
        """Members may connect their own accounts (the OAuth key is set), or have one made here (the PDS is)."""
        return client_key() is not None or hosted.configured()

    def kind_of(self, variant):
        """The OAuth client, or the PDS here for a hosted account, which needs no app."""
        return 'bluesky_hosted' if variant == hosted.HOSTED else self.name

    def sendable(self, connection) -> bool:
        """A hosted account takes copies only while its slot is active."""
        return connection.variant != hosted.HOSTED or connection.slot_state == hosted.ACTIVE

    def fits(self, post) -> bool:
        """Every post fits: one that cannot go whole goes as a card."""
        return True

    def authorize_url(self, variant, state, redirect_to, pending, hint=''):
        """Find the sign-in server from what the member typed (a handle, a DID, a server's address or nothing), push the
        request to it, and send them there. Refused where only accounts made here are offered. A name that is no handle
        anyone answers for is tried as a server. `pending['identity']` asks for the wider scope."""
        if client_key() is None:
            raise Permanent(_('Connecting an existing Bluesky account is not set up here.'))
        hint = (hint or '').strip().lstrip('@').lower()
        did = login_hint = None
        if hint.startswith('did:'):
            did = login_hint = hint
        elif hint and HANDLE.fullmatch(hint):
            did = resolve_handle(hint)
            login_hint = hint if did else None
        if did:
            server = pds_of(did_document(did))
        elif hint.startswith('https://'):
            server = _origin(hint)
        elif hint and HANDLE.fullmatch(hint):
            server = f'https://{hint}'
        elif hint:
            raise Permanent(_('That is neither a handle nor a server.'))
        else:
            server = current_app.config.get('BLUESKY_DEFAULT_SERVER') or DEFAULT_SERVER
        issuer, metadata = authorization_server(server)
        dpop_jwk = new_key_jwk()
        verifier = secrets.token_urlsafe(48)
        scope = IDENTITY_SCOPE if pending.get('identity') else SCOPE
        form = {'response_type': 'code', 'redirect_uri': redirect_uri(), 'scope': scope, 'state': state,
                'code_challenge': _b64(hashlib.sha256(verifier.encode()).digest()), 'code_challenge_method': 'S256'}
        if login_hint:
            form['login_hint'] = login_hint
        answer = _auth_post(metadata['pushed_authorization_request_endpoint'], issuer, dpop_jwk, form).json()
        pending.update({'issuer': issuer, 'did': did, 'verifier': verifier, 'dpop_jwk': dpop_jwk,
                        'token_endpoint': metadata['token_endpoint'],
                        'revocation_endpoint': metadata.get('revocation_endpoint')})
        return f"{metadata['authorization_endpoint']}?{urlencode({'client_id': client_id(), 'request_uri': answer['request_uri']})}"

    def finish(self, variant, args, redirect_to, pending):
        """The code for tokens. Checks that the answer came from the server we asked, that the account is the one named,
        and that this server really is that account's: a sign-in may start from a server alone, which could then claim
        anybody. An identity that was asked for and not fully granted changes nothing."""
        if args.get('iss') != pending['issuer']:
            raise Permanent(_('That answer came from the wrong sign-in server.'))
        answer = _auth_post(pending['token_endpoint'], pending['issuer'], pending['dpop_jwk'], {
            'grant_type': 'authorization_code', 'code': args.get('code', ''), 'redirect_uri': redirect_uri(),
            'code_verifier': pending['verifier']}).json()
        sub = answer.get('sub')
        if answer.get('token_type') != 'DPoP' or 'atproto' not in str(answer.get('scope', '')).split() or \
                not isinstance(sub, str) or not sub.startswith('did:'):
            raise Permanent(_('Bluesky gave tokens PieFed cannot use.'))
        if pending.get('did') and sub != pending['did']:
            raise Permanent(_('You signed in as a different account than the one you named.'))
        document = did_document(sub)
        pds = pds_of(document)
        if authorization_server(pds)[0] != pending['issuer']:   # a server-started sign-in may name any account
            raise Permanent(_("That sign-in server does not hold this account."))
        granted = str(answer.get('scope', ''))
        tokens = {'access_token': answer['access_token'], 'refresh_token': answer.get('refresh_token'),
                  'expires_at': time.time() + int(answer.get('expires_in') or 300), 'dpop_jwk': pending['dpop_jwk'],
                  'pds': pds, 'issuer': pending['issuer'], 'token_endpoint': pending['token_endpoint'],
                  'revocation_endpoint': pending.get('revocation_endpoint'), 'did': sub, 'scope': granted}
        identity = bool(pending.get('identity')) and identity_granted(granted)
        if pending.get('identity') and not identity:
            raise Permanent(_('Bluesky did not allow follows and replies: nothing was changed.'))
        return [Account(remote_id=sub, remote_name=handle_of(document) or sub, tokens=tokens, variant='oauth',
                        identity=identity)]

    def refresh(self, tokens):
        """New tokens. Must run under the connection's lock (tokens.usable_tokens): a refresh token used twice ends the
        whole session."""
        if tokens.get('kind') == hosted.HOSTED:
            return hosted.refresh(tokens)
        if not tokens.get('refresh_token'):
            raise AuthFailed(_('This connection has expired.'))
        answer = _auth_post(tokens['token_endpoint'], tokens['issuer'], tokens['dpop_jwk'], {
            'grant_type': 'refresh_token', 'refresh_token': tokens['refresh_token']}).json()
        if answer.get('sub') != tokens['did']:
            raise AuthFailed(_('Bluesky refreshed a different account.'))
        return {**tokens, 'access_token': answer['access_token'], 'scope': answer.get('scope') or tokens.get('scope'),
                'refresh_token': answer.get('refresh_token') or tokens['refresh_token'],
                'expires_at': time.time() + int(answer.get('expires_in') or 300)}

    def send(self, post, tokens, connection, progress=None):
        """Write the post's record. A hosted account takes its turn in the PDS-wide budget just before that."""
        progress = progress or Progress()
        if tokens.get('kind') == hosted.HOSTED:
            kind = 'backfill' if progress.data.get('backfill') else 'post'
            uri = records.send_copy(post, hosted.HostedSession(tokens), progress, lambda: hosted.spend(kind))
        else:
            uri = records.send_copy(post, OAuthSession(tokens), progress)
        return Sent(remote_id=uri, remote_url=records.web_url(uri))

    def delete(self, tokens, remote_id):
        """Delete the record, in its turn in the budget for a hosted account."""
        if tokens.get('kind') == hosted.HOSTED:
            hosted.spend('delete')
            records.delete_record(hosted.HostedSession(tokens), remote_id)
        else:
            records.delete_record(OAuthSession(tokens), remote_id)

    def revoke(self, tokens):
        """End the session at its server. Not for a hosted account, which is deactivated or deleted instead."""
        if tokens.get('revocation_endpoint') and tokens.get('refresh_token'):
            _auth_post(tokens['revocation_endpoint'], tokens['issuer'], tokens['dpop_jwk'], {
                'token': tokens['refresh_token'], 'token_type_hint': 'refresh_token'})


SERVICE = register(BlueskyService())
