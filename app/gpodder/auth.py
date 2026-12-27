"""Signing in to gpodder sync. An app password (app.oauth_server.tokens.issue_app_password) by HTTP Basic signs in any
call; AntennaPod sends it to login.json alone and carries the `sessionid` cookie that sets: the token's id, signed, for
a day. Every call re-reads the token, so revoking its app ends a session at once. The path's user name must be the
person signed in. The login gate leaves these routes to this check, as require_oauth's.

Failed sign-ins are counted per address and account named in the path, and refused with a 429 past MAX_FAILURES in
FAILURE_WINDOW, checked before a password is tried. By account too, since onion clients share one address key, as people
behind one NAT do. Good calls are never counted: Kasts and gPodder send Basic on every one. A counter of its own, not a
limiter decorator, which on this wrapper would sit on no routed view (tests/test_onion_guard_limits.py).
"""
from functools import wraps

from flask import current_app, g, jsonify, make_response, request
from itsdangerous import BadSignature, URLSafeTimedSerializer

import app.extensions as app_pkg
from app.extensions import db, rate_limit_key
from app.models import OAuthToken, User
from app.oauth_scopes import GPODDER_SCOPE, covers
from app.oauth_server import tokens
from app.oauth_server.protect import record_use
from app.gpodder import bp
from app.storefront import act_in_this_request

COOKIE, COOKIE_PATH, SESSION_SECONDS = 'sessionid', '/api/2/', 24 * 60 * 60
FAILURE_KEY, MAX_FAILURES, FAILURE_WINDOW = 'gpodder_login_fail:{}', 20, 60 * 60


def _serializer() -> URLSafeTimedSerializer:
    """Signs the session cookie, under a salt of its own."""
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='gpodder-session')


def _usable(token: OAuthToken | None) -> bool:
    """Whether the token is live and covers gpodder sync."""
    return token is not None and covers(token.scope, GPODDER_SCOPE) and tokens.usable_token(token)


def _from_basic() -> OAuthToken | None:
    """The app password Basic carries, if the name with it is its person's."""
    auth = request.authorization
    if auth is None or auth.type != 'basic' or not auth.username or not auth.password:
        return None
    token = tokens.token_for(auth.password)
    if not _usable(token):
        return None
    user = db.session.get(User, token.user_id)
    return token if user.user_name.lower() == auth.username.strip().lower() else None


def _from_cookie() -> OAuthToken | None:
    """The token the session cookie names, read again so that a revoked one is refused, as is one of another domain."""
    value = request.cookies.get(COOKIE)
    if not value:
        return None
    try:
        token_id = _serializer().loads(value, max_age=SESSION_SECONDS)
    except BadSignature:
        return None
    token = db.session.get(OAuthToken, token_id) if isinstance(token_id, int) else None
    return token if _usable(token) and token.revoked_at is None and token.domain == tokens.here() else None


def failure_key(username: str) -> str:
    """The Redis key that counts failed sign-ins at this account from this address."""
    return FAILURE_KEY.format(f'{rate_limit_key()}:{username.lower()}')


def _too_many_failures(username: str) -> int:
    """The seconds until this address may try again at `username`, or 0 if it may now."""
    key = failure_key(username)
    if int(app_pkg.redis_client.get(key) or 0) < MAX_FAILURES:
        return 0
    return max(app_pkg.redis_client.ttl(key), 1)


def _failed(username: str):
    """Count a failed sign-in and answer it. The window runs from the first failure."""
    key = failure_key(username)
    with app_pkg.redis_client.pipeline() as pipe:
        pipe.incr(key)
        pipe.expire(key, FAILURE_WINDOW, nx=True)
        pipe.execute()
    return unauthorised()


def unauthorised():
    """The 401 that asks an app for Basic credentials."""
    response = make_response(jsonify({'error': 'unauthorized'}), 401)
    response.headers['WWW-Authenticate'] = 'Basic realm="PieFed"'
    return response


def signed_in(view):
    """The route acts for the person an app password names, by Basic or the session cookie, who must be the path's
    `username`. Sets g.gpodder_user and g.gpodder_token."""
    @wraps(view)
    def guarded(username, *args, **kwargs):
        wait = _too_many_failures(username)
        if wait:
            response = make_response(jsonify({'error': 'Too many failed sign-ins: try again later'}), 429)
            response.headers['Retry-After'] = str(wait)
            return response
        # Basic, when sent, decides alone: a wrong password fails even beside a good session cookie
        token = _from_basic() if request.authorization is not None else _from_cookie()
        if token is None:
            return _failed(username)
        user = db.session.get(User, token.user_id)
        if user.user_name.lower() != username.lower():
            return _failed(username)
        act_in_this_request(user.home_domain())
        record_use(token)
        g.gpodder_user, g.gpodder_token = user, token
        return view(username, *args, **kwargs)
    guarded.has_own_login_gate = True
    return guarded


@bp.route('/api/2/auth/<username>/login.json', methods=['POST'])
@signed_in
def login(username):
    """Set the session cookie for apps that send the app password only here."""
    response = make_response('', 200)
    response.set_cookie(COOKIE, _serializer().dumps(g.gpodder_token.id), max_age=SESSION_SECONDS, path=COOKIE_PATH,
                        httponly=True, secure=request.scheme == 'https', samesite='Lax')
    return response


@bp.route('/api/2/auth/<username>/logout.json', methods=['POST'])
@signed_in
def logout(username):
    """Drop the session cookie. The app password stays valid: revoking its app is what ends it."""
    response = make_response('', 200)
    response.delete_cookie(COOKIE, path=COOKIE_PATH)
    return response
