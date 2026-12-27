"""What an API route asks of an OAuth token: unrevoked, its person still able to sign in, its scopes covering the route.
Refusals are Mastodon's.
"""
from datetime import timedelta
from functools import wraps

from flask import g, jsonify, request

from app.extensions import db
from app.bearer import bearer_credentials
from app.models import OAuthToken, User, utcnow
from app.oauth_scopes import covers
from app.oauth_server import tokens
from app.storefront import act_in_this_request
from app.utils import login_required_here

LAST_USED_RESOLUTION = timedelta(hours=1)


def bearer_token() -> OAuthToken | None:
    """The usable token this request's `Authorization: Bearer` header carries, or None."""
    credentials = bearer_credentials(request.headers.get('Authorization'))
    if credentials is None:
        return None
    token = tokens.token_for(credentials)
    return token if token is not None and tokens.usable_token(token) else None


def _refuse(status: int, error: str):
    """Mastodon's JSON error, with RFC 6750's challenge on a 401."""
    response = jsonify({'error': error})
    if status == 401:
        # RFC 6750 §3.1: a request that lacks any authentication information (none, or another scheme) gets the
        # challenge without an error code
        has_credentials = bearer_credentials(request.headers.get('Authorization')) is not None
        response.headers['WWW-Authenticate'] = 'Bearer error="invalid_token"' if has_credentials else 'Bearer'
    return response, status


def insufficient_scope(scope: str):
    """Mastodon's refusal of a token whose scopes do not cover `scope`: 403 with RFC 6750 §3.1's challenge, which
    names the error and the scope the request needs."""
    response = jsonify({'error': 'This action is outside the authorized scopes'})
    response.headers['WWW-Authenticate'] = f'Bearer error="insufficient_scope", scope="{scope}"'
    return response, 403


def record_use(token: OAuthToken) -> None:
    """Note when `token` was last used, for the authorised apps page. Written at most once an hour, to spare a commit on
    every request.
    """
    now = utcnow()
    if token.last_used_at is None or token.last_used_at < now - LAST_USED_RESOLUTION:
        token.last_used_at = now
        db.session.commit()


def require_oauth(scope: str | None = None, user_required: bool = True, optional: bool = False, public: bool = False):
    """The route needs a token covering `scope`, and one acting for a person unless `user_required` is False. Sets
    g.oauth_token and g.oauth_user (None for an app's own token, or for nobody). The request then acts as on the
    person's home domain. On a private instance an app's own token is refused. With `optional`, a request with no
    Authorization header comes in as nobody, as Mastodon's public reads do, except on a private instance; a header
    that does not check out is still refused. With `public`, the route answers what the web serves logged out on a
    private instance too (its about, privacy and sign-up pages: app.login_gate.OPEN), so neither nobody nor an app's
    own token is refused there.
    """
    def decorator(view):
        @wraps(view)
        def guarded(*args, **kwargs):
            if optional and 'Authorization' not in request.headers and (public or not login_required_here()):
                g.oauth_token, g.oauth_user = None, None
                return view(*args, **kwargs)
            token = bearer_token()
            if token is None:
                return _refuse(401, 'The access token is invalid')
            if scope is not None and not covers(token.scope, scope):
                return insufficient_scope(scope)
            if token.user_id is None and login_required_here() and not public:
                return _refuse(401, 'The access token is invalid')
            if user_required and token.user_id is None:
                return _refuse(422, 'This method requires an authenticated user')
            user = db.session.get(User, token.user_id) if token.user_id else None
            if user is not None:
                act_in_this_request(user.home_domain())
            record_use(token)
            g.oauth_token, g.oauth_user = token, user
            return view(*args, **kwargs)
        # The login gate (app.login_gate._has_own_gate) leaves the token to this check, scope and all: the gate
        # lets no OAuth token past on its own, so one cannot reach a route that would read it as nobody
        guarded.has_own_login_gate = True
        return guarded
    return decorator
