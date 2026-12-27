"""The OAuth 2 authorization server: Authlib's, over app.oauth_server.tokens."""
import time
from functools import cached_property

from authlib.integrations.flask_oauth2 import AuthorizationServer as FlaskAuthorizationServer
from authlib.integrations.flask_oauth2.requests import FlaskOAuth2Payload, FlaskOAuth2Request
from authlib.oauth2.rfc6749 import InvalidGrantError, InvalidRequestError, InvalidScopeError, UnauthorizedClientError, grants
from authlib.oauth2.rfc7009 import RevocationEndpoint as _RevocationEndpoint
from authlib.oauth2.rfc7636 import CodeChallenge
from flask import request as flask_request
from werkzeug.datastructures import MultiDict

from app.extensions import db, limiter
from app.models import OAuthApp, User
from app.oauth_scopes import covers
from app.oauth_server import admin_scopes, cimd, tokens
from app.shared.auth import log_in_with_password

_SECRET_OR_PKCE = ['client_secret_basic', 'client_secret_post', 'none']


def _fields(request) -> MultiDict:
    """The request's fields: its form and query, or a JSON object's string values, which Mastodon also takes."""
    body = request.get_json(silent=True) if request.is_json else None
    if not isinstance(body, dict):
        return request.values
    fields = MultiDict(request.args)
    for name, value in body.items():
        if isinstance(value, str):
            fields[name] = value
    return fields


class _Payload(FlaskOAuth2Payload):
    """Authlib's request payload, reading a JSON body as well as a form."""

    @cached_property
    def data(self):
        """The request's fields, which every grant reads."""
        return _fields(self._request)


class _Request(FlaskOAuth2Request):
    """Authlib's OAuth 2 request over this app's payload, so every grant takes JSON as Mastodon does."""

    def __init__(self, request):
        super().__init__(request)
        self.payload = _Payload(request)

    @property
    def form(self):
        """The refresh grant reads its token from here rather than from the payload."""
        return self.payload.data


class AuthorizationServer(FlaskAuthorizationServer):
    """Authlib's Flask server, making its requests as `_Request`. One instance, `server`, holds every grant."""

    def create_oauth2_request(self, request):
        """Wrap the current Flask request for the grants."""
        return _Request(flask_request)


class _S256Only(CodeChallenge):
    """PKCE, required of an app that has no secret (RFC 9700), optional for one that has; S256 only, as `plain`
    protects nothing a code does not."""
    SUPPORTED_CODE_CHALLENGE_METHOD = ['S256']


class AuthorizationCodeGrant(grants.AuthorizationCodeGrant):
    """The authorization code grant, its codes stored by app.oauth_server.tokens."""

    TOKEN_ENDPOINT_AUTH_METHODS = _SECRET_OR_PKCE

    def save_authorization_code(self, code, request):
        """Store the code once the person has allowed the app. Admin scopes are kept only for a person holding the role
        they map to (app.oauth_server.admin_scopes).
        """
        payload = request.payload.data
        # The redirect as asked for: blank when the app left it out, so its token request need not send one (RFC 6749
        # 4.1.3: required there only if it was in the authorization request)
        tokens.store_code(code, request.client, request.user, request.payload.redirect_uri or '',
                          admin_scopes.granted(request.scope, request.user), payload.get('code_challenge'),
                          payload.get('code_challenge_method'))

    def query_authorization_code(self, code, client):
        """The unexpired code given to this app on this domain, or None."""
        return tokens.code_for(client, code)

    def delete_authorization_code(self, authorization_code):
        """End a code once exchanged, as it works only once."""
        db.session.delete(authorization_code)
        db.session.commit()

    def authenticate_user(self, authorization_code):
        """The code's person, or None when they can no longer sign in."""
        user = db.session.get(User, authorization_code.user_id)
        return user if tokens.usable_user(user) else None


class RefreshTokenGrant(grants.RefreshTokenGrant):
    """A new access and refresh token for the old refresh token, which ends with its access token. Only with the app's
    secret, which every app here has: a stolen refresh token is no use alone."""
    TOKEN_ENDPOINT_AUTH_METHODS = ['client_secret_basic', 'client_secret_post']
    INCLUDE_NEW_REFRESH_TOKEN = True

    def create_token_response(self):
        """The old token is claimed before the new pair is made, once checked: two refreshes at once get one pair."""
        if not tokens.claim(self.request.refresh_token):
            raise InvalidGrantError()
        return super().create_token_response()

    def authenticate_refresh_token(self, refresh_token):
        """Unknown, revoked, or its person can no longer sign in: all invalid_grant (RFC 6749 5.2)."""
        credential = tokens.refresh_token_for(refresh_token)
        return credential if credential is not None and tokens.usable_token(credential) else None

    def authenticate_user(self, credential):
        """The person the refresh token acts for."""
        return db.session.get(User, credential.user_id)

    def revoke_old_credential(self, credential):
        """Nothing to do: the old token has already ended."""
        pass   # claimed in create_token_response, before the new pair


PASSWORD_LIMIT = '20/hour'  # noqa: S105 - a rate limit, not a password
OTP_FIELD = 'otp'
OTP_HEADER = 'X-PeerTube-OTP'   # where PeerTube's own apps send it instead (its OTP.HEADER_NAME)
SECOND_FACTOR_REFUSALS = ('missing_totp_token', 'incorrect_totp_token')   # app.shared.auth.second_factor_refusal


class PasswordGrant(grants.ResourceOwnerPasswordCredentialsGrant):
    """PeerTube's login: a username and password for a token, from this domain's PeerTube local client only, with every
    check of the API's password login. Any refusal is invalid_grant, so it never tells which names have accounts.

    The guess limit is the grant's own, one bucket per address whichever endpoint and whichever form of request (form,
    JSON, query) reached it: a limit on a route, deciding from one form, could be walked round. Going over it aborts
    429.
    """
    TOKEN_ENDPOINT_AUTH_METHODS = ['client_secret_basic', 'client_secret_post']

    def authenticate_token_endpoint_client(self):
        """Only this domain's local client, before any password is looked at. (Not in validate_token_request: a scan
        of app/ reads any validate_<name> as a WTForms inline validator, tests/test_post_and_user_forms.py.)"""
        client = super().authenticate_token_endpoint_client()
        if client.client_id != tokens.local_client_id():
            raise UnauthorizedClientError("The client is not authorized to use 'grant_type=password'")
        return client

    def _second_factor(self):
        """The code an account with two-factor authentication logs in with, as every API password login asks it: the
        `otp` field, in whichever form the request came, else PeerTube's header. Missing, the login refuses such an
        account invalid_grant `missing_totp_token`; wrong, `incorrect_totp_token`.
        """
        return self.request.payload.data.get(OTP_FIELD) or flask_request.headers.get(OTP_HEADER)

    def authenticate_user(self, username, password):
        """The person the name and password belong to, under the guess limit, or invalid_grant."""
        if not username or not password:
            raise InvalidRequestError("Missing 'username' or 'password' in request.")
        with limiter.shared_limit(PASSWORD_LIMIT, scope='oauth-password-grant'):   # limit() keys by endpoint too
            user = self._checked_user(username, password)
        if user is None:
            raise InvalidGrantError('Invalid credentials')
        return user

    def _checked_user(self, username, password):
        """The person after every check of the API's password login, or None for a refusal that must not say why."""
        try:
            user = log_in_with_password(username, password, self._second_factor())
        except Exception as refusal:   # The one exception the login raises for every refusal; an abort passes through
            if str(refusal) == 'incorrect_login':
                return None
            if str(refusal) in SECOND_FACTOR_REFUSALS:   # Told apart, as Lemmy's login does, after a right password
                raise InvalidGrantError(description=str(refusal))
            raise
        return user if tokens.usable_user(user) else None


class ClientCredentialsGrant(grants.ClientCredentialsGrant):
    """An app's own token, with no person behind it: read only. Only with the app's secret."""
    TOKEN_ENDPOINT_AUTH_METHODS = ['client_secret_basic', 'client_secret_post']

    def create_token_response(self):
        """Refuse any scope beyond read, then issue the token."""
        # Here rather than in validate_token_request: a scan of app/ for WTForms inline validators reads any
        # validate_<name> as one (tests/test_post_and_user_forms.py). Nothing is issued before this runs.
        if not all(covers('read', name) for name in (self.request.payload.scope or 'read').split()):
            raise InvalidScopeError("An app's own token can only read.")
        return super().create_token_response()


class RevocationEndpoint(_RevocationEndpoint):
    """Either token of a pair ends both (RFC 7009). One nobody knows is no error; another app's is refused."""
    CLIENT_AUTH_METHODS = _SECRET_OR_PKCE

    def query_token(self, token_string, token_type_hint):
        """The token named, as either half of a pair; the hint only says which to try first."""
        if token_type_hint == 'refresh_token':
            return tokens.refresh_token_for(token_string) or tokens.token_for(token_string)
        return tokens.token_for(token_string) or tokens.refresh_token_for(token_string)

    def revoke_token(self, token, request):
        """End the pair."""
        tokens.revoke(token)


def _query_client(client_id):
    """A registered app, or one a Client ID Metadata Document names (app.oauth_server.cimd), which may raise
    cimd.TemporarilyUnavailable."""
    if cimd.is_url(client_id):
        return cimd.client(client_id)
    return OAuthApp.query.filter_by(client_id=client_id).first() if client_id else None


def _generate_token(grant_type, client, user=None, scope=None, expires_in=None, include_refresh_token=True):
    """Mastodon's token: no expiry, its scope and when it was made. PeerTube's apps ask for no scope, and get what the
    local client may do. A person's names their actor (the SWICG Basic Profile's activitypub_actor_id). A
    metadata-document client gets no refresh token: refreshing needs a secret here.
    """
    if not scope:
        scope = client.scope if grant_type == 'password' else 'read'
    token = {'token_type': 'Bearer', 'access_token': tokens.new_secret(), 'scope': scope,
             'created_at': int(time.time())}
    if user is not None:
        token['activitypub_actor_id'] = user.public_url()
        if include_refresh_token and not client.from_metadata_document:
            token['refresh_token'] = tokens.new_secret()
    return token


def _save_token(token, request):
    """Store what `_generate_token` made, as digests."""
    tokens.store_token(request.client, request.user, token['scope'], token['access_token'], token.get('refresh_token'))


server = AuthorizationServer()
server.register_grant(AuthorizationCodeGrant, [_S256Only(required=True)])
server.register_grant(RefreshTokenGrant)
server.register_grant(ClientCredentialsGrant)
server.register_grant(PasswordGrant)
server.register_endpoint(RevocationEndpoint)


def init_app(app):
    """Attach the server to the Flask app. Called when the blueprint is registered."""
    server.init_app(app, query_client=_query_client, save_token=_save_token)
    server.register_token_generator('default', _generate_token)
