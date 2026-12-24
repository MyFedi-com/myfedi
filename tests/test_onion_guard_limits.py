"""Onion abuse limits (onion storefront spec 2026-10-17, sections 3.7 and 3.7a).

Every onion visitor shares the Tor container's address, so onion rate limits are keyed by session, and by account for
the API. A sid only counts once the browser has sent it back: a sid minted during the request, and every cookieless
or unauthenticated onion client, share the one `onion-anon` bucket per endpoint. A cookieless request to a rate-limited
web route is sent round once to pick up a session cookie (session first), and failed onion logins slow that account
down. Clearnet is unchanged throughout.

The `app` fixture is session-scoped, so every config change is a monkeypatch and is undone. The rate limiter is off
for the suite (conftest `disable_rate_limiter`); the tests that need it build their own app with it on, as
tests/test_home_live.py does, and reset its storage before and after.
"""
import ast
import functools
import inspect
import pathlib
import re
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import request, session
from sqlalchemy import event
from werkzeug.datastructures import Headers
from werkzeug.exceptions import TooManyRequests
from werkzeug.security import generate_password_hash

import app as app_pkg
import app.models as models
import app.onion_guard as onion_guard
from app import app_bcrypt, create_app, db, limiter, rate_limit_key
from app.auth.util import find_user
from app.models import SiteDomain, User
from app.storefront import domain_for_host
from app.onion import ONION_ANON_KEY, arrived_onion_sid, mint_onion_sid
from app.onion_guard import (ACCOUNT_FAILURE_KEY, COOKIE_CHECK, LOGIN_FAILURE_TTL, ONION_SESSION_ENDPOINTS,
                             ONION_SESSION_EXEMPT, TYPED_FAILURE_KEY, clear_onion_login_failures,
                             onion_session_missing, OnionLoginGate, reserve_onion_login_attempt,
                             resolve_onion_api_rate_key, same_url)
from app.request_hooks import ONION_POLICY, ONION_POLICY_WITHOUT_NONCE, SCRIPT_POLICY
from app.storefront import clear_domain_cache
from tests.conftest import TestConfig
from tests.factories import make_instance, make_user

PROXY = '10.89.0.2'
TOR_CONTAINER = '10.89.0.7'
ONION_URL = 'http://abc.onion'
CLEARNET_URL = 'https://test.piefed.local'
MARKER = {'X-PieFed-Via': 'onion', 'X-Forwarded-For': TOR_CONTAINER}
FROM_CADDY = {'REMOTE_ADDR': PROXY}
LOGIN = {'timezone': 'UTC', 'submit': 'Log In'}
PASSWORD = 'correct horse battery'


@pytest.fixture(autouse=True)
def cheap_hashes(monkeypatch):
    """These tests are about counters, waits and answers, not hash cost: set_password and the dummy hash use pbkdf2 at
    one iteration, so each verification is microseconds, not scrypt's 0.1 s. Every login still verifies exactly the
    hashes it would, which is what the "costs like a wrong password" tests count. Hash cost and method are pinned in
    tests/test_unknown_login_timing.py."""
    monkeypatch.setattr('app.models.generate_password_hash',
                        functools.partial(generate_password_hash, method='pbkdf2:sha256:1'))
    models.dummy_password_hash.cache_clear()
    probe = models.User()
    probe.set_password('x')
    assert probe.password_hash.startswith('pbkdf2:sha256:1$')   # the patch took: a slow hash here would be a slow test
    yield
    models.dummy_password_hash.cache_clear()


@pytest.fixture(autouse=True)
def login_form(monkeypatch):
    """The login page, without its template: the suite turns CSRF off, and auth/login.html needs form.csrf_token."""
    monkeypatch.setattr('app.auth.routes.render_login_form', lambda form: 'the login form')


@pytest.fixture(autouse=True)
def proof_given(monkeypatch):
    """Every onion login here carries its proof-of-work (task 10, tests/test_onion_pow.py, which also shows the proof
    is checked before anything here runs): these tests are about what comes after it."""
    monkeypatch.setattr('app.auth.routes.onion_proof_refused', lambda form: False)


def _seed_failures(key: str, count: int) -> None:
    """`count` failed onion logins on counter `key`, the latest of them now: the state reserve_onion_login_attempt
    reads and counts on. Written to Redis directly, as the reservation itself writes it."""
    redis = app_pkg.onion_redis_client
    redis.hset(key, mapping={'count': count, 'last': onion_guard._now()})
    redis.expire(key, LOGIN_FAILURE_TTL)


def typed_failures(typed: str, count: int) -> None:
    _seed_failures(TYPED_FAILURE_KEY.format(typed.strip().lower()), count)


def account_failures(account_id: int, count: int) -> None:
    _seed_failures(ACCOUNT_FAILURE_KEY.format(account_id), count)


def onion_get(client, path, headers=None, **kwargs):
    return client.get(path, base_url=ONION_URL, headers={**MARKER, **(headers or {})}, environ_base=FROM_CADDY,
                      **kwargs)


def onion_post(client, path, headers=None, **kwargs):
    return client.post(path, base_url=ONION_URL, headers={**MARKER, **(headers or {})}, environ_base=FROM_CADDY,
                       **kwargs)


def onion_context(app, path='/', headers=None, cookie=None):
    """A request context shaped as ProxyFix leaves an onion request; `cookie` is a session to send in."""
    headers = Headers({**MARKER, 'Host': 'abc.onion', **(headers or {})})
    if cookie is not None:
        value = app.session_interface.get_signing_serializer(app).dumps(cookie)
        headers.add('Cookie', f'{app.config["SESSION_COOKIE_NAME"]}={value}')
    return app.test_request_context(path, headers=headers,
                                    environ_base={'REMOTE_ADDR': TOR_CONTAINER, 'werkzeug.proxy_fix.orig': FROM_CADDY})


def session_cookie(app, data):
    return app.session_interface.get_signing_serializer(app).dumps(data)


def flashes(client):
    with client.session_transaction(base_url=ONION_URL) as stored:
        return ' '.join(message for _, message in stored.get('_flashes', []))


def a_session(client):
    """Session first, as a browser does it: the cookieless 303 sets the cookie and the client keeps it."""
    response = onion_get(client, '/auth/login')
    assert response.status_code == 303
    return response


# --------------------------------------------------------------------------
# Session first (3.7a C)
# --------------------------------------------------------------------------

def test_cookieless_get_redirects(app, onion_guard_limits_onion):
    client = app.test_client(use_cookies=False)
    response = onion_get(client, '/auth/login?next=%2Fc%2Fnews&x=%C3%A9')
    assert response.status_code == 303
    assert response.headers['Location'] == '/auth/login?next=%2Fc%2Fnews&x=%C3%A9&' + COOKIE_CHECK
    assert any(h.startswith(app.config['SESSION_COOKIE_NAME'] + '=') for h in response.headers.getlist('Set-Cookie'))


def test_the_cookie_round_trip_lands_on_the_same_url(app, onion_guard_limits_onion):
    client = app.test_client()
    first = onion_get(client, '/auth/login?next=%2Fc%2Fnews')
    back = onion_get(client, first.headers['Location'])
    assert back.status_code == 303
    assert back.headers['Location'] == '/auth/login?next=%2Fc%2Fnews'
    page = onion_get(client, back.headers['Location'])
    assert page.status_code == 200
    assert page.get_data(as_text=True) == 'the login form'


def test_cookieless_post_refused_softly(app, onion_guard_limits_onion):
    client = app.test_client()
    with patch('app.auth.routes.process_login') as process_login:
        response = onion_post(client, '/auth/login', data={'user_name': 'alice', 'password': PASSWORD, **LOGIN})
        assert response.status_code == 303
        assert response.headers['Location'] == '/auth/login?' + COOKIE_CHECK
        landed = onion_get(client, onion_get(client, response.headers['Location']).headers['Location'])
    process_login.assert_not_called()
    assert landed.status_code == 200
    assert 'Please try again' in flashes(client)


def test_a_client_that_refuses_the_cookie_gets_a_page_not_a_loop(app, onion_guard_limits_onion):
    client = app.test_client(use_cookies=False)
    first = onion_get(client, '/auth/login?next=%2Fx')
    again = onion_get(client, first.headers['Location'])
    assert again.status_code == 400
    assert 'Location' not in again.headers
    body = again.get_data(as_text=True)
    assert 'cookie' in body.lower()
    assert 'href="/auth/login?next=%2Fx"' in body
    posted = onion_post(client, first.headers['Location'], data={'user_name': 'alice', 'password': PASSWORD, **LOGIN})
    assert posted.status_code == 400


def test_the_marker_is_only_stripped_from_a_get(app, onion_guard_limits_onion):
    client = app.test_client()
    a_session(client)
    with patch('app.auth.routes.process_login', return_value='processed') as process_login:
        response = onion_post(client, '/auth/login?' + COOKIE_CHECK,
                              data={'user_name': 'alice', 'password': PASSWORD, **LOGIN})
    assert response.status_code == 200
    process_login.assert_called_once()


@pytest.mark.parametrize('url, path_info, location', [
    ('/', '//evil.example/a', '/evil.example/a'),
    ('/', '/a\\b', '/a%5Cb'),
    ('/caf%C3%A9', None, '/caf%C3%A9'),
])
def test_the_redirect_target_is_a_path_on_this_storefront(app, url, path_info, location):
    """Built from the path, never from Host: a doubled slash or a backslash would make it protocol-relative."""
    overrides = {'PATH_INFO': path_info} if path_info else {}
    with app.test_request_context(url, environ_overrides=overrides, headers={'Host': 'evil.example'}):
        assert same_url([]) == location
        assert same_url([b'a=1', COOKIE_CHECK.encode()]) == f'{location}?a=1&{COOKIE_CHECK}'


def test_a_session_cookie_without_a_sid_is_let_through(app, onion_guard_limits_onion):
    """A client that kept a session cookie (from any page) is not cookieless. It gets a sid now; this request is
    still in the shared bucket because the sid has not come back yet."""
    client = app.test_client(use_cookies=False)
    cookie = session_cookie(app, {'_fresh': False})
    response = onion_get(client, '/auth/login', headers={'Cookie': f'{app.config["SESSION_COOKIE_NAME"]}={cookie}'})
    assert response.status_code == 200
    assert response.headers.getlist('Set-Cookie')


def test_api_requests_are_never_sent_round(app, onion_guard_limits_onion):
    client = app.test_client(use_cookies=False)
    response = onion_post(client, '/api/alpha/user/login', json={'username': 'alice', 'password': PASSWORD})
    assert response.status_code != 303


def test_a_route_without_a_limit_is_not_sent_round(app, onion_guard_limits_onion):
    client = app.test_client(use_cookies=False)
    assert onion_get(client, '/robots.txt').status_code == 200


def test_clearnet_cookieless_unchanged(app, onion_guard_limits_onion):
    client = app.test_client(use_cookies=False)
    assert client.get('/auth/login', base_url=CLEARNET_URL).status_code == 200
    assert client.get('/auth/login?' + COOKIE_CHECK, base_url=CLEARNET_URL).status_code == 200
    with patch('app.auth.routes.process_login', return_value='processed') as process_login:
        response = client.post('/auth/login', base_url=CLEARNET_URL,
                               data={'user_name': 'alice', 'password': PASSWORD, **LOGIN})
    assert response.status_code == 200
    process_login.assert_called_once()
    # The marker from anywhere but Caddy is a clearnet request
    spoofed = client.get('/auth/login', base_url=ONION_URL, headers=MARKER, environ_base={'REMOTE_ADDR': '203.0.113.9'})
    assert spoofed.status_code == 200


def test_onion_session_missing(app, onion_guard_limits_onion):
    with onion_context(app, '/auth/login'):
        assert onion_session_missing()
    with onion_context(app, '/auth/login', cookie={'x': 1}):
        assert not onion_session_missing()
    with onion_context(app, '/robots.txt'):
        assert not onion_session_missing()
    with app.test_request_context('/auth/login', base_url=CLEARNET_URL):
        assert not onion_session_missing()


# --------------------------------------------------------------------------
# Which endpoints are session first
# --------------------------------------------------------------------------

# A `@limiter.limit` decorator at the start of a line, with any whitespace or line continuation around the dot
LIMIT_DECORATOR_RE = re.compile(r'^([ \t]*)@[ \t]*limiter[\s\\]*\.[\s\\]*limit\b', re.MULTILINE)


def is_limit_decorator(decorator) -> bool:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    return isinstance(target, ast.Attribute) and target.attr == 'limit' \
        and isinstance(target.value, ast.Name) and target.value.id == 'limiter'


def decorated_function(source: str, at: int, indent: str):
    """The function a decorator starting at `at` decorates, by parsing from it to the end of the function's header
    (with a `pass` body), so a decorator or header split over several lines is read as Python reads it. Parsing
    only these few lines, not each whole file, is what keeps the scan fast."""
    lines = source[at:].splitlines()
    for end in range(1, len(lines) + 1):
        snippet = '\n'.join(lines[:end]) + f'\n{indent}    pass\n'
        try:
            tree = ast.parse(f'if 1:\n{snippet}' if indent else snippet)
        except SyntaxError:
            continue
        node = tree.body[0].body[0] if indent else tree.body[0]
        assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and \
            any(is_limit_decorator(d) for d in node.decorator_list), f'not a limit decorator: {lines[0]}'
        return node.name
    raise AssertionError(f'no function after: {lines[0]}')


def limiter_decorated_functions():
    """(file, function name) of every function under app/ with a `@limiter.limit(...)` decorator."""
    root = pathlib.Path(app_pkg.__file__).resolve().parent
    found = set()
    for path in root.rglob('*.py'):
        source = path.read_text(encoding='utf-8')
        for match in LIMIT_DECORATOR_RE.finditer(source):
            found.add((str(path), decorated_function(source, match.start(), match.group(1))))
    return found


def test_every_limited_endpoint_is_session_first_or_exempt(app):
    functions = limiter_decorated_functions()
    endpoints = {}
    for endpoint, view in app.view_functions.items():
        original = inspect.unwrap(view)
        key = (str(pathlib.Path(original.__code__.co_filename).resolve()), original.__name__)
        if key in functions:
            endpoints.setdefault(key, set()).add(endpoint)
    assert set(endpoints) == functions, f'decorated but not routed: {functions - set(endpoints)}'
    limited = set().union(*endpoints.values())
    assert ONION_SESSION_ENDPOINTS.isdisjoint(ONION_SESSION_EXEMPT)
    assert limited == ONION_SESSION_ENDPOINTS | ONION_SESSION_EXEMPT, \
        f'add to ONION_SESSION_ENDPOINTS or ONION_SESSION_EXEMPT: {limited - ONION_SESSION_ENDPOINTS - ONION_SESSION_EXEMPT}'
    assert {'auth.login', 'auth.register', 'auth.reset_password_request', 'auth.resend_email'} <= ONION_SESSION_ENDPOINTS
    assert isinstance(ONION_SESSION_ENDPOINTS, frozenset)


# --------------------------------------------------------------------------
# The rate-limit key
# --------------------------------------------------------------------------

def test_a_minted_sid_is_the_shared_key(app, onion_guard_limits_onion):
    with onion_context(app, '/auth/login'):
        assert rate_limit_key() == ONION_ANON_KEY
        assert session['onion_sid']                       # minted, so the response sends it
        assert rate_limit_key() == ONION_ANON_KEY         # and it stays shared for the rest of this request


def test_a_round_tripped_sid_is_its_own_key(app, onion_guard_limits_onion):
    with onion_context(app, '/auth/login', cookie={'onion_sid': 'sid-a'}):
        assert rate_limit_key() == 'onion-session:sid-a'
    with onion_context(app, '/auth/login', cookie={'onion_sid': 'sid-b'}):
        assert rate_limit_key() == 'onion-session:sid-b'


def test_the_arrived_sid_is_read_before_any_mint(app, onion_guard_limits_onion):
    with onion_context(app, '/auth/login'):
        mint_onion_sid()
        assert arrived_onion_sid() is None
        assert rate_limit_key() == ONION_ANON_KEY
    with onion_context(app, '/auth/login', cookie={'onion_sid': 'sid-a'}):
        mint_onion_sid()
        assert session['onion_sid'] == 'sid-a'


def test_clearnet_key_is_still_the_ip(app, onion_guard_limits_onion):
    with app.test_request_context('/auth/login', environ_base={'REMOTE_ADDR': '9.9.9.9'}):
        assert rate_limit_key() == '9.9.9.9'
        assert 'onion_sid' not in session


def api_user(onion):
    make_instance('test.piefed.local', software='piefed')
    user = make_user(None, 'apiuser', local=True)
    user.verified = True
    db.session.commit()
    return user


def test_an_onion_api_request_is_keyed_by_its_account(app, onion_guard_limits_onion):
    user = api_user(onion_guard_limits_onion)
    with onion_context(app, '/api/alpha/site', {'Authorization': f'Bearer {user.encode_jwt_token()}'}):
        resolve_onion_api_rate_key()
        assert rate_limit_key() == f'onion-user:{user.id}'
        assert 'onion_sid' not in session   # an API client keeps no cookies, so none is minted


@pytest.mark.parametrize('headers', [{}, {'Authorization': 'Bearer not-a-token'}, {'Authorization': 'Basic x'}])
def test_an_unauthenticated_onion_api_request_is_shared(app, onion_guard_limits_onion, headers):
    with onion_context(app, '/api/alpha/site', headers):
        resolve_onion_api_rate_key()
        assert rate_limit_key() == ONION_ANON_KEY
        assert 'onion_sid' not in session


def test_an_api_session_cookie_does_not_make_a_session_key(app, onion_guard_limits_onion):
    with onion_context(app, '/api/alpha/site', cookie={'onion_sid': 'sid-a'}):
        resolve_onion_api_rate_key()
        assert rate_limit_key() == ONION_ANON_KEY


def test_an_application_error_while_authorising_is_not_swallowed(app, onion_guard_limits_onion):
    with onion_context(app, '/api/alpha/site', {'Authorization': 'Bearer x'}), \
            patch('app.onion_guard.authorise_api_user', side_effect=RuntimeError('storage down')):
        with pytest.raises(RuntimeError):
            resolve_onion_api_rate_key()


def test_the_api_hook_leaves_clearnet_and_web_alone(app, onion_guard_limits_onion):
    with patch('app.onion_guard.authorise_api_user') as authorise:
        with app.test_request_context('/api/alpha/site', headers={'Authorization': 'Bearer x'}):
            resolve_onion_api_rate_key()
        with onion_context(app, '/auth/login', {'Authorization': 'Bearer x'}):
            resolve_onion_api_rate_key()
    authorise.assert_not_called()


# --------------------------------------------------------------------------
# The limits themselves, with the limiter on
# --------------------------------------------------------------------------

class LimitedConfig(TestConfig):
    RATELIMIT_ENABLED = True
    ONION_PROXY_IP = PROXY


@pytest.fixture
def limits(onion_guard_limits_limited_app, onion_guard_limits_onion):
    limiter.reset()
    limiter.enabled = True
    try:
        yield onion_guard_limits_limited_app
    finally:
        limiter.reset()
        limiter.enabled = False


def test_session_bucket(limits):
    """/auth/login is "300 per day;10 per 5 minutes". Each onion session has its own 10."""
    a, b = limits.test_client(), limits.test_client()
    a_session(a)
    a_session(b)
    statuses = [onion_get(a, '/auth/login').status_code for _ in range(11)]
    assert statuses[:10] == [200] * 10 and statuses[10] == 429
    assert onion_get(b, '/auth/login').status_code == 200


def test_a_cookie_dropping_client_never_reaches_the_view(limits):
    client = limits.test_client(use_cookies=False)
    assert {onion_get(client, '/auth/login').status_code for _ in range(15)} == {303}


def test_minted_sids_share_one_bucket(limits):
    """A client that replays a session cookie without a sid, dropping each new sid it is given, is never in a
    bucket of its own: every request is `onion-anon`, shared with every other such client."""
    stale = f'{limits.config["SESSION_COOKIE_NAME"]}={session_cookie(limits, {"_fresh": False})}'
    statuses = []
    for _ in range(11):
        client = limits.test_client(use_cookies=False)
        response = onion_get(client, '/auth/login', headers={'Cookie': stale})
        statuses.append(response.status_code)
    assert statuses[:10] == [200] * 10 and statuses[10] == 429
    a = limits.test_client()
    a_session(a)
    assert onion_get(a, '/auth/login').status_code == 200   # a round-tripped sid is not in that bucket


def test_cookieless_clients_share_a_limit_where_there_is_no_redirect(limits):
    """/api/is_ip_banned (60 per minute) is not session first. Cookieless onion callers share its one bucket."""
    statuses = [onion_post(limits.test_client(use_cookies=False), '/api/is_ip_banned', data={'ip_addresses': ''})
                .status_code for _ in range(61)]
    assert 429 not in statuses[:60] and statuses[60] == 429


def test_a_breached_api_limit_is_a_json_429(limits):
    """The code-keyed app-wide 429 handler wins over the API blueprints' own, so it has to answer in JSON itself."""
    client = limits.test_client(use_cookies=False)
    assert [onion_get(client, '/api/alpha/onion_probe').status_code for _ in range(2)] == [200, 200]
    refused = onion_get(client, '/api/alpha/onion_probe')
    assert refused.status_code == 429
    assert refused.is_json
    body = refused.get_json()
    assert body['code'] == 429 and body['status'] == 'Bad Request'
    assert 0 < int(refused.headers['Retry-After']) <= 61


def test_onion_api_buckets_are_per_account(limits):
    with limits.app_context():
        make_instance('test.piefed.local', software='piefed')
        one, two = make_user(None, 'apione', local=True), make_user(None, 'apitwo', local=True)
        one.verified = two.verified = True
        db.session.commit()
        bearer = {u.user_name: {'Authorization': f'Bearer {u.encode_jwt_token()}'} for u in (one, two)}
    client = limits.test_client(use_cookies=False)
    def probe(headers):
        return onion_get(client, '/api/alpha/onion_probe', headers=headers).status_code
    assert [probe(bearer['apione']) for _ in range(3)] == [200, 200, 429]
    assert probe(bearer['apitwo']) == 200
    assert [probe({}) for _ in range(3)] == [200, 200, 429]
    assert probe({'Authorization': 'Bearer forged'}) == 429   # shares the unauthenticated bucket
    assert probe(bearer['apitwo']) == 200


# --------------------------------------------------------------------------
# The per-account login delay (3.7)
# --------------------------------------------------------------------------

def test_login_delay_formula(app, onion_redis, onion_guard_limits_clock):
    """None for the first 5 failures, then doubling from 2 s, capped at 300 s, counted from the latest failure."""
    typed_failures('alice', 5)
    assert reserve_onion_login_attempt('alice').wait == 0   # the 6th goes ahead, and is counted
    assert reserve_onion_login_attempt('alice').wait == 2
    onion_guard_limits_clock.t += 2
    assert reserve_onion_login_attempt('alice').wait == 0   # the 7th
    assert reserve_onion_login_attempt('alice').wait == 4
    onion_guard_limits_clock.t += 1.5
    assert reserve_onion_login_attempt('alice').wait == 3
    typed_failures('alice', 36)
    assert reserve_onion_login_attempt('alice').wait == 300
    assert onion_redis.hget('onion_login_fail:typed:alice', 'count') == '36'   # a refused attempt is not counted
    assert 3500 < onion_redis.ttl('onion_login_fail:typed:alice') <= 3600


def test_the_clock_is_the_wall_clock():
    assert abs(onion_guard._now() - time.time()) < 60


def test_the_key_is_the_lower_case_name(app, onion_redis, onion_guard_limits_clock):
    assert [reserve_onion_login_attempt(' Alice ').wait for _ in range(6)] == [0] * 6
    assert reserve_onion_login_attempt('ALICE').wait == 2
    assert onion_redis.exists('onion_login_fail:typed:alice')
    clear_onion_login_failures('aLiCe')
    assert not onion_redis.exists('onion_login_fail:typed:alice')
    assert reserve_onion_login_attempt('alice').wait == 0


def test_reserving_is_the_failure(app, onion_redis, onion_guard_limits_clock):
    """An attempt is counted when it is let through, before its password is checked. A failure needs nothing more;
    a success clears the counter. So the first 5 attempts are free, the 6th still goes ahead, and then the wait is
    2 s from the 6th."""
    assert [reserve_onion_login_attempt('alice').wait for _ in range(6)] == [0] * 6
    assert onion_redis.hget('onion_login_fail:typed:alice', 'count') == '6'
    assert reserve_onion_login_attempt('alice').wait == 2
    assert onion_redis.hget('onion_login_fail:typed:alice', 'count') == '6'   # a refused attempt is not counted
    assert 3500 < onion_redis.ttl('onion_login_fail:typed:alice') <= 3600
    clear_onion_login_failures('alice')
    assert reserve_onion_login_attempt('alice').wait == 0


def test_parallel_attempts_get_one_per_wait_window(app, onion_redis, onion_guard_limits_clock):
    """N attempts arriving together, none of them finished yet: only one goes ahead per window."""
    typed_failures('alice', 5)
    assert [reserve_onion_login_attempt('alice').wait for _ in range(10)] == [0] + [2] * 9
    onion_guard_limits_clock.t += 2
    assert [reserve_onion_login_attempt('alice').wait for _ in range(10)] == [0] + [4] * 9
    onion_guard_limits_clock.t += 4
    assert [reserve_onion_login_attempt('alice').wait for _ in range(3)] == [0, 8, 8]
    assert onion_redis.hget('onion_login_fail:typed:alice', 'count') == '8'


def test_an_account_in_backoff_is_refused_silently(app, onion_redis, onion_guard_limits_clock):
    """A typed identifier that is free, naming an account in backoff, is refused without a wait to show (`hidden`),
    and counted on both counters like a wrong password. The typed counter's own backoff is the visible one."""
    account_failures(42, 6)
    gate = reserve_onion_login_attempt('alice@example.com', 42)
    assert gate == OnionLoginGate(wait=0, hidden=True) and not gate.proceed
    assert onion_redis.hget('onion_login_fail:acct:42', 'count') == '7'
    assert onion_redis.hget('onion_login_fail:typed:alice@example.com', 'count') == '1'
    # The account's name typed is a typed counter of its own, free here: hidden too, never a visible wait
    assert reserve_onion_login_attempt('alice', 42) == OnionLoginGate(hidden=True)
    assert onion_redis.hget('onion_login_fail:acct:42', 'count') == '8'   # 8 failures: an 8 s hidden wait
    onion_guard_limits_clock.t += 8
    assert reserve_onion_login_attempt('alice@example.com', 42).proceed
    assert reserve_onion_login_attempt('nobody').proceed


def test_a_concurrent_change_is_retried(app, onion_redis, onion_guard_limits_clock, monkeypatch):
    """Another attempt reserving between the read and the write aborts this transaction (WATCH); it is decided
    again on the new state, so the two are never both let through."""
    typed_failures('alice', 6)
    onion_guard_limits_clock.t += 2
    raced = []

    def racing_now():
        if not raced:
            raced.append(1)
            onion_redis.hincrby('onion_login_fail:typed:alice', 'count', 1)   # another attempt was let through meanwhile
            onion_redis.hset('onion_login_fail:typed:alice', 'last', onion_guard_limits_clock.t)
        return onion_guard_limits_clock.t
    monkeypatch.setattr('app.onion_guard._now', racing_now)
    assert reserve_onion_login_attempt('alice').wait == 4
    assert onion_redis.hget('onion_login_fail:typed:alice', 'count') == '7'


def test_a_one_second_wait_is_singular(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off):
    client = app.test_client()
    a_session(client)
    for _ in range(6):
        web_login(client, 'alice', 'wrong password')
    onion_guard_limits_clock.t += 1.5
    web_login(client, 'alice', PASSWORD)
    assert 'Please try again in 1 second.' in flashes(client)
    assert onion_guard.onion_wait_message(1).endswith('in 1 second.')
    assert onion_guard.onion_wait_message(300).endswith('in 300 seconds.')


def test_endless_contention_is_a_short_wait(app, onion_redis, onion_guard_limits_clock, monkeypatch):
    typed_failures('alice', 6)
    onion_guard_limits_clock.t += 2

    def always_racing():
        onion_redis.hset('onion_login_fail:typed:alice', 'other', onion_guard_limits_clock.t)
        return onion_guard_limits_clock.t
    monkeypatch.setattr('app.onion_guard._now', always_racing)
    assert reserve_onion_login_attempt('alice').wait == 2   # a wait a real backoff can show, not a tell
    assert onion_redis.hget('onion_login_fail:typed:alice', 'count') == '6'


def web_login(client, user_name, password, **kwargs):
    return onion_post(client, '/auth/login', data={'user_name': user_name, 'password': password, **LOGIN}, **kwargs)


def logged_in(response):
    return response.status_code == 302 and not response.headers['Location'].endswith('/auth/login')




@pytest.fixture
def alpha_api(app, monkeypatch):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')


def test_login_delay_grows(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off):
    client = app.test_client()
    a_session(client)
    for _ in range(6):
        assert not logged_in(web_login(client, 'alice', 'wrong password'))
    refused = web_login(client, 'alice', PASSWORD)
    assert not logged_in(refused)
    assert 'try again in 2 seconds' in flashes(client)
    assert onion_redis.hget('onion_login_fail:typed:alice', 'count') == '6'   # a refused attempt is not a failure
    onion_guard_limits_clock.t += 2
    assert not logged_in(web_login(client, 'alice', 'wrong password'))
    assert not logged_in(web_login(client, 'alice', PASSWORD))
    assert 'try again in 4 seconds' in flashes(client)


def answer(client, response):
    """What a login attempt shows: its status, where it sends the browser, and the messages it flashed."""
    with client.session_transaction(base_url=ONION_URL) as stored:
        flashed = stored.pop('_flashes', [])
    return (response.status_code, response.headers.get('Location'), ' '.join(message for _, message in flashed),
            [tuple(item) for item in flashed], response.get_data())


def test_an_account_in_backoff_answers_like_a_wrong_password(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off):
    """After 6 failures typed as 'alice', alice's email with the CORRECT password gets exactly the answer an unknown
    email with a wrong password gets: no wait message, nothing linking the email to the account. 'alice' itself
    still shows the wait."""
    client = app.test_client()
    a_session(client)
    for _ in range(6):
        web_login(client, ' Alice ', 'wrong password')
    answer(client, onion_get(client, '/robots.txt'))
    unknown = answer(client, web_login(client, 'nobody@example.com', 'wrong password'))
    hidden = answer(client, web_login(client, 'ALICE@example.com', PASSWORD))
    assert hidden == unknown
    assert 'Invalid user name or password' in hidden[2] and 'try again' not in hidden[2].lower()
    assert 'Please try again in 2 seconds' in answer(client, web_login(client, 'alice', PASSWORD))[2]
    assert onion_redis.hget('onion_login_fail:typed:alice@example.com', 'count') == '1'   # counted like a failure


def test_failures_as_an_email_never_show_through_the_accounts_name(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off,
                                                                   alpha_api):
    """The re-review's linkage attack: a baseline attempt typed as the name U, 6 wrong ones typed as an email E, then U
    again. If E's attempts filled a counter U's attempts show a wait from, U's answer would say E is U's email. U's
    typed counter is its own, so U gets only the hidden account cap: the wrong-password answer, no wait."""
    client = app.test_client()
    a_session(client)
    baseline = answer(client, web_login(client, 'alice', 'wrong password'))
    for _ in range(6):
        web_login(client, 'alice@example.com', 'wrong password')
    answer(client, onion_get(client, '/robots.txt'))
    assert answer(client, web_login(client, 'alice', 'wrong password')) == baseline
    assert answer(client, web_login(client, 'alice', PASSWORD)) == baseline
    api = app.test_client(use_cookies=False)
    wrong = onion_post(api, '/api/alpha/user/login', json={'username': 'nobody', 'password': 'wrong one'})
    hidden = onion_post(api, '/api/alpha/user/login', json={'username': 'alice', 'password': PASSWORD})
    assert (hidden.status_code, hidden.get_data()) == (wrong.status_code, wrong.get_data())


def test_rotating_variants_does_not_reset_the_delay(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off):
    client = app.test_client()
    a_session(client)
    variants = ['alice', 'ALICE@example.com', ' aLiCe ', 'alice@EXAMPLE.com', 'ALICE', 'Alice@example.com ']
    for typed in variants:
        assert not logged_in(web_login(client, typed, 'wrong password'))
    assert onion_redis.hget(f'onion_login_fail:acct:{onion_guard_limits_alice.id}', 'count') == '6'
    assert not logged_in(web_login(client, 'aLICE@example.COM', PASSWORD))   # a variant whose own counter is free
    assert onion_redis.hget(f'onion_login_fail:acct:{onion_guard_limits_alice.id}', 'count') == '7'
    onion_guard_limits_clock.t += 4
    assert logged_in(web_login(client, 'alice@example.com', PASSWORD))
    assert not onion_redis.exists(f'onion_login_fail:acct:{onion_guard_limits_alice.id}')   # a success clears the account's counter
    assert not onion_redis.exists('onion_login_fail:typed:alice@example.com')   # and the one it was typed as


def test_unknown_identifiers_behave_like_known_ones(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off):
    client = app.test_client()
    a_session(client)
    for typed in ('Nobody ', 'alice'):
        for _ in range(6):
            web_login(client, typed, 'wrong password')
    messages = []
    for typed in ('nobody', 'alice'):
        with client.session_transaction(base_url=ONION_URL) as stored:
            stored.pop('_flashes', None)
        web_login(client, typed, PASSWORD)
        messages.append(flashes(client))
    assert messages[0] == messages[1] and 'Please try again in 2 seconds' in messages[0]


def test_api_login_counts_the_account_too(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off, alpha_api):
    client = app.test_client(use_cookies=False)
    for _ in range(6):
        onion_post(client, '/api/alpha/user/login', json={'username': 'Alice', 'password': 'wrong one'})
    unknown = onion_post(client, '/api/alpha/user/login', json={'username': 'nobody@example.com', 'password': 'x' * 8})
    hidden = onion_post(client, '/api/alpha/user/login', json={'username': 'alice@example.com', 'password': PASSWORD})
    assert (hidden.status_code, hidden.get_data()) == (unknown.status_code, unknown.get_data()) \
        and hidden.status_code == 400
    assert onion_post(client, '/api/alpha/user/login', json={'username': 'alice', 'password': PASSWORD}) \
        .status_code == 429


def test_success_clears(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off):
    client = app.test_client()
    a_session(client)
    for _ in range(6):
        web_login(client, 'alice', 'wrong password')
    onion_guard_limits_clock.t += 2
    assert logged_in(web_login(client, 'alice', PASSWORD))
    assert not onion_redis.exists('onion_login_fail:typed:alice')


# --------------------------------------------------------------------------
# A default-domain account logging in over the onion, by its full handle
# --------------------------------------------------------------------------

FIRST_HANDLE = 'dora@test.piefed.local'


@pytest.fixture
def dora(onion_guard_limits_onion):
    """An account of the PRIMARY domain: on the onion she is reached as dora@test.piefed.local."""
    local = make_instance('test.piefed.local', software='piefed')
    make_user(local, 'founder', local=True)   # id 1 is exempt from every ban check
    user = make_user(local, 'dora', local=True)
    user.site_domain_id = SiteDomain.query.filter_by(domain='test.piefed.local').first().id
    user.email = 'dora@example.com'
    user.verified = True
    user.set_password(PASSWORD)
    db.session.commit()
    return user


def test_a_primary_domain_account_logs_in_on_the_onion_by_its_handle(app, dora, onion_redis, onion_guard_limits_clock, ldap_off):
    client = app.test_client()
    a_session(client)
    assert logged_in(web_login(client, FIRST_HANDLE, PASSWORD))


def test_a_bare_primary_domain_name_is_nobody_on_the_onion(app, dora, onion_redis, onion_guard_limits_clock, ldap_off):
    client = app.test_client()
    a_session(client)
    assert not logged_in(web_login(client, 'dora', PASSWORD))


def test_failures_typed_as_a_handle_make_the_next_attempt_wait(app, dora, onion_redis, onion_guard_limits_clock, ldap_off):
    client = app.test_client()
    a_session(client)
    for _ in range(6):
        web_login(client, FIRST_HANDLE, 'wrong password')
    assert onion_redis.hget(f'onion_login_fail:typed:{FIRST_HANDLE}', 'count') == '6'
    assert onion_redis.hget(f'onion_login_fail:acct:{dora.id}', 'count') == '6'
    assert not logged_in(web_login(client, FIRST_HANDLE, PASSWORD))
    assert 'Please try again in 2 seconds' in flashes(client)


def test_a_hot_primary_domain_account_answers_like_a_wrong_password(app, dora, onion_redis, onion_guard_limits_clock, ldap_off):
    """The account is in backoff and her email is typed with the CORRECT password: no wait message, nothing linking
    the email to the account, the same answer as an unknown email."""
    account_failures(dora.id, 6)
    client = app.test_client()
    a_session(client)
    unknown = answer(client, web_login(client, 'nobody@example.com', 'wrong password'))
    hidden = answer(client, web_login(client, 'DORA@example.com', PASSWORD))
    assert hidden == unknown
    assert 'Invalid user name or password' in hidden[2] and 'try again' not in hidden[2].lower()
    typed_failures(FIRST_HANDLE, 6)
    assert 'Please try again' in answer(client, web_login(client, FIRST_HANDLE, PASSWORD))[2]


def test_a_success_clears_both_counters_of_a_primary_domain_account(app, dora, onion_redis, onion_guard_limits_clock, ldap_off):
    typed_failures(FIRST_HANDLE, 2)
    account_failures(dora.id, 2)
    client = app.test_client()
    a_session(client)
    assert logged_in(web_login(client, FIRST_HANDLE, PASSWORD))
    assert not onion_redis.exists(f'onion_login_fail:typed:{FIRST_HANDLE}')
    assert not onion_redis.exists(f'onion_login_fail:acct:{dora.id}')


def test_api_login_of_a_primary_domain_account_over_the_onion(app, dora, onion_redis, onion_guard_limits_clock, ldap_off, alpha_api):
    client = app.test_client(use_cookies=False)
    for _ in range(6):
        onion_post(client, '/api/alpha/user/login', json={'username': FIRST_HANDLE, 'password': 'wrong one'})
    assert onion_post(client, '/api/alpha/user/login', json={'username': FIRST_HANDLE, 'password': PASSWORD}) \
        .status_code == 429
    onion_guard_limits_clock.t += 2
    assert onion_post(client, '/api/alpha/user/login', json={'username': FIRST_HANDLE, 'password': PASSWORD}) \
        .status_code == 200
    assert not onion_redis.exists(f'onion_login_fail:acct:{dora.id}')


def test_delay_onion_only(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off, alpha_api):
    typed_failures('alice', 10)
    client = app.test_client()
    response = client.post('/auth/login', base_url=CLEARNET_URL,
                           data={'user_name': 'alice@abc.onion', 'password': 'wrong password', **LOGIN})
    assert not logged_in(response)
    assert onion_redis.hget('onion_login_fail:typed:alice', 'count') == '10'   # a clearnet failure is not counted
    assert logged_in(client.post('/auth/login', base_url=CLEARNET_URL,
                                 data={'user_name': 'alice@abc.onion', 'password': PASSWORD, **LOGIN}))
    assert onion_redis.exists('onion_login_fail:typed:alice')                  # nor does a clearnet success clear it
    api = client.post('/api/alpha/user/login', base_url=CLEARNET_URL,
                      json={'username': 'alice@abc.onion', 'password': PASSWORD})
    assert api.status_code == 200


def test_delay_covers_api(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off, alpha_api):
    client = app.test_client(use_cookies=False)
    for _ in range(6):
        response = onion_post(client, '/api/alpha/user/login', json={'username': 'Alice', 'password': 'wrong one'})
        assert response.status_code == 400
    refused = onion_post(client, '/api/alpha/user/login', json={'username': 'alice', 'password': PASSWORD})
    # The app-wide 429 handler answers every 429 (the limiter's own too), in JSON under /api/, keeping the wait text
    assert refused.status_code == 429
    assert refused.is_json
    assert re.search(r'in \d+ seconds?\.?$', refused.get_json()['message'])
    assert 'jwt' not in refused.get_data(as_text=True)
    onion_guard_limits_clock.t += 2
    assert onion_post(client, '/api/alpha/user/login', json={'username': 'nobody', 'password': 'x' * 8}) \
        .status_code == 400
    accepted = onion_post(client, '/api/alpha/user/login', json={'username': 'alice', 'password': PASSWORD})
    assert accepted.status_code == 200 and accepted.get_json()['jwt']
    assert not onion_redis.exists('onion_login_fail:typed:alice')
    assert onion_redis.hget('onion_login_fail:typed:nobody', 'count') == '1'


# --------------------------------------------------------------------------
# find_user's profile-URL lookup takes the name literally
# --------------------------------------------------------------------------

@pytest.fixture
def profiled(onion_guard_limits_alice):
    """Local accounts carry their actor URL. carol was renamed, so only her profile URL still says 'carol'."""
    onion_guard_limits_alice.ap_profile_id = 'http://abc.onion/u/alice'
    carol = make_user(None, 'carol2', local=True)
    carol.ap_profile_id = 'http://abc.onion/u/carol'
    carol.site_domain_id = onion_guard_limits_alice.site_domain_id
    db.session.commit()
    return SimpleNamespace(alice=onion_guard_limits_alice, carol=carol)


@pytest.mark.parametrize('typed', ['%', 'alic_', 'a%', '_lice', 'alic\\e', 'alic%', 'carol%', '___'])
def test_wildcards_match_no_profile_url(app, profiled, typed):
    assert find_user(typed, domain_for_host('abc.onion')) is None


def test_a_profile_url_still_finds_its_account(app, profiled):
    assert find_user('carol', domain_for_host('abc.onion')).id == profiled.carol.id
    assert find_user(' CAROL ', domain_for_host('abc.onion')).id == profiled.carol.id


def queries_run_by_find_user(typed):
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        # the domain list and the domain's settings are cached, whoever is typed, and not what is counted
        if 'FROM site_domain' not in statement and 'FROM domain_config' not in statement:
            statements.append((statement, parameters))

    event.listen(db.engine, 'before_cursor_execute', record)
    try:
        found = find_user(typed, domain_for_host('abc.onion'))
    finally:
        event.remove(db.engine, 'before_cursor_execute', record)
    return found, statements


def test_find_user_runs_the_same_three_queries_whatever_matches(app, profiled):
    """The query count must not tell which names have accounts; each lookup is its own, parameterised, equality."""
    by_name, name_queries = queries_run_by_find_user('alice')
    by_email, email_queries = queries_run_by_find_user('Alice@Example.com')
    by_profile, profile_queries = queries_run_by_find_user('carol')
    nobody, no_queries = queries_run_by_find_user('nobody')
    assert (by_name.id, by_email.id, by_profile.id, nobody) == (profiled.alice.id, profiled.alice.id,
                                                                profiled.carol.id, None)
    assert len(name_queries) == len(email_queries) == len(profile_queries) == len(no_queries) == 3
    assert all(' OR ' not in statement for statement, _ in no_queries)
    assert all('nobody' not in statement for statement, _ in no_queries)   # the typed text is a bound parameter
    assert all('nobody' in str(parameters) for _, parameters in no_queries)


def test_find_user_prefers_a_name_then_an_email_then_a_profile_url(app, profiled):
    profiled.carol.email = 'alice'   # an email that is also alice's user name
    db.session.commit()
    assert find_user('alice', domain_for_host('abc.onion')).id == profiled.alice.id   # the name beats the email
    profiled.alice.user_name = 'renamed'
    db.session.commit()
    # the email beats alice's profile URL
    assert find_user('alice', domain_for_host('abc.onion')).id == profiled.carol.id
    profiled.carol.email = 'other@example.com'
    db.session.commit()
    assert find_user('alice', domain_for_host('abc.onion')).id == profiled.alice.id   # only the profile URL is left


def test_a_wildcard_cannot_log_in(app, profiled, ldap_off):
    client = app.test_client()
    assert not logged_in(client.post('/auth/login', base_url=CLEARNET_URL,
                                     data={'user_name': '%', 'password': PASSWORD, **LOGIN}))
    assert logged_in(client.post('/auth/login', base_url=CLEARNET_URL,
                                 data={'user_name': 'alice@abc.onion', 'password': PASSWORD, **LOGIN}))


# --------------------------------------------------------------------------
# verify_credentials checks a password too
# --------------------------------------------------------------------------

def verify(client, username, password, onion=True):
    post = onion_post if onion else (lambda c, path, **kw: c.post(path, base_url=CLEARNET_URL, **kw))
    return post(client, '/api/alpha/user/verify_credentials', json={'username': username, 'password': password})


def test_verify_credentials_honours_the_delay(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, alpha_api):
    client = app.test_client(use_cookies=False)
    assert [verify(client, 'alice', 'wrong one').status_code for _ in range(6)] == [400] * 6
    assert verify(client, 'alice', PASSWORD).status_code == 429
    assert verify(client, 'alice@abc.onion', PASSWORD, onion=False).status_code == 200   # clearnet is not delayed
    onion_guard_limits_clock.t += 2
    assert verify(client, 'alice', PASSWORD).status_code == 200
    assert not onion_redis.exists('onion_login_fail:typed:alice')


def test_verify_credentials_counts_with_login(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off, alpha_api):
    """Guesses here slow down /user/login and the other way round, and an account in backoff answers as a wrong
    password does."""
    client = app.test_client(use_cookies=False)
    for _ in range(3):
        verify(client, 'alice', 'wrong one')
        onion_post(client, '/api/alpha/user/login', json={'username': 'alice', 'password': 'wrong one'})
    assert onion_post(client, '/api/alpha/user/login', json={'username': 'alice', 'password': PASSWORD}) \
        .status_code == 429
    unknown = verify(client, 'nobody@example.com', 'wrong one')
    hidden = verify(client, 'alice@example.com', PASSWORD)
    assert (hidden.status_code, hidden.get_data()) == (unknown.status_code, unknown.get_data()) == \
        (400, unknown.get_data())
    onion_guard_limits_clock.t += 300
    assert verify(client, 'alice@example.com', PASSWORD).status_code == 200
    assert not onion_redis.exists(f'onion_login_fail:acct:{onion_guard_limits_alice.id}')
    assert not onion_redis.exists('onion_login_fail:typed:alice@example.com')


# --------------------------------------------------------------------------
# A hidden refusal costs what a wrong password costs
# --------------------------------------------------------------------------

def hidden_web(app, client):
    a_session(client)
    return logged_in(web_login(client, 'alice@example.com', PASSWORD))


def hidden_api(app, client):
    return onion_post(client, '/api/alpha/user/login',
                      json={'username': 'alice@example.com', 'password': PASSWORD}).status_code == 200


def hidden_verify(app, client):
    return verify(client, 'alice@example.com', PASSWORD).status_code == 200


@pytest.mark.parametrize('attempt', [hidden_web, hidden_api, hidden_verify])
def test_a_hidden_refusal_hashes_the_password_once(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off, alpha_api, attempt):
    """The account is in backoff: the correct password is refused, but only after the same hash verification a wrong
    password gets, because it goes through the same check_password, told to refuse."""
    account_failures(onion_guard_limits_alice.id, 6)
    with patch('app.models.check_password_hash', wraps=models.check_password_hash) as verified:
        assert not attempt(app, app.test_client())
    verified.assert_called_once()
    assert verified.call_args.args == (onion_guard_limits_alice.password_hash, PASSWORD)


@pytest.mark.parametrize('attempt', [hidden_web, hidden_api, hidden_verify])
def test_a_legacy_bcrypt_hash_costs_its_bcrypt_check(app, onion_guard_limits_alice, onion_redis, onion_guard_limits_clock, ldap_off, alpha_api, attempt):
    """check_password falls back to bcrypt for a legacy hash, so the hidden refusal does too; and a refused match is
    not re-saved, as an accepted one would be."""
    legacy = app_bcrypt.generate_password_hash(PASSWORD, rounds=4).decode()   # bcrypt's cheapest cost: still bcrypt
    onion_guard_limits_alice.password_hash = legacy
    db.session.commit()
    account_failures(onion_guard_limits_alice.id, 6)
    with patch('app.models.app_bcrypt.check_password_hash', wraps=app_bcrypt.check_password_hash) as bcrypt_verified:
        assert not attempt(app, app.test_client())
    bcrypt_verified.assert_called_once_with(legacy, PASSWORD)
    db.session.refresh(onion_guard_limits_alice)
    assert onion_guard_limits_alice.password_hash == legacy


def test_check_password_refuse_still_verifies(app, onion_guard_limits_alice):
    assert onion_guard_limits_alice.check_password(PASSWORD) is True
    with patch('app.models.check_password_hash', wraps=models.check_password_hash) as verified:
        assert onion_guard_limits_alice.check_password(PASSWORD, refuse=True) is False
    verified.assert_called_once()


@pytest.fixture
def bob(onion_guard_limits_alice):
    user = make_user(db.session.get(User, onion_guard_limits_alice.id).instance, 'bob', local=True)
    user.email = 'bob@example.com'
    user.verified = True
    user.set_password('bob has his own password')
    db.session.commit()
    return user


@pytest.mark.parametrize('ldap', [True, False], ids=['ldap', 'no-ldap'])
def test_a_hidden_refusal_runs_the_whole_wrong_password_flow(app, onion_guard_limits_alice, bob, onion_redis, onion_guard_limits_clock, monkeypatch,
                                                             request, ldap):
    """alice's account is in backoff and her email is typed with her CORRECT password; bob's email is typed with a
    wrong one. The two answers are the same in every part (status, Location, each flash with its category, body),
    and with LDAP on each tries the directory bind once."""
    bind = request.getfixturevalue('directory') if ldap else None
    if not ldap:
        request.getfixturevalue('ldap_off')
    account_failures(onion_guard_limits_alice.id, 6)
    client = app.test_client()
    a_session(client)
    calls = []
    for typed, password in (('bob@example.com', 'a wrong password'), ('alice@example.com', PASSWORD)):
        before = bind.call_count if ldap else 0
        calls.append((answer(client, web_login(client, typed, password)), (bind.call_count if ldap else 0) - before))
    assert calls[0] == calls[1]
    (status, location, text, flashed, _), binds = calls[1]
    assert status == 302 and location.endswith('/auth/login') and binds == (1 if ldap else 0)
    assert flashed[-1][0] == 'error' and 'Invalid user name' in text
    if ldap:
        assert len(flashed) == 1   # nothing about the directory
    assert User.query.count() == 3   # the bind's success created no one


def test_verify_password_hash_is_total(app):
    probe = User()
    probe.set_password('a good password')
    assert models.verify_password_hash(probe.password_hash, ' a good password ') == (True, False)
    assert models.verify_password_hash(probe.password_hash, None) == (False, False)   # not a string: no match
    assert models.verify_password_hash('not a hash', 'x') == (False, False)



def test_an_onion_429_has_the_onion_policy_and_is_an_onion_response(limits):
    """A real 429: /auth/login's limit, which Flask-Limiter checks as the view is called, once every before_request has
    run. It has the onion's policy, with the request's own nonce, and is rewritten for the onion. A clearnet 429 is the
    primary domain's, with no policy, as before."""
    client = limits.test_client()
    a_session(client)
    rewritten = []

    def recording(body, storefront):
        rewritten.append(storefront.domain)
        return body

    def fresh(get):
        with limits.app_context():   # a request of its own, as in production: nothing in g from the one before
            return get()
    with patch('app.storefront.rewrite_links', side_effect=recording):
        refused = [fresh(lambda: onion_get(client, '/auth/login')) for _ in range(11)][10]
    assert refused.status_code == 429
    nonce = re.search(r"'nonce-([^']+)'", refused.headers['Content-Security-Policy'])[1]
    assert refused.headers['Content-Security-Policy'] == ONION_POLICY.format(nonce=nonce)
    assert rewritten[-1] == 'abc.onion'
    clearnet = limits.test_client()
    refused = [fresh(lambda: clearnet.get('/auth/login', base_url=CLEARNET_URL)) for _ in range(11)][10]
    assert refused.status_code == 429
    # the clearnet's own policy, the script policy every page has, signed in or not
    nonce = re.search(r"'nonce-([^']+)'", refused.headers['Content-Security-Policy'])[1]
    assert refused.headers['Content-Security-Policy'] == SCRIPT_POLICY.format(nonce=nonce)


@pytest.fixture
def refused_first(limits):
    """A limit Flask-Limiter checks in its own before_request (a default, application or blueprint limit: this app sets
    none today), which runs before `resolve_storefront`: the 429 is made with no storefront resolved and no nonce."""
    def over_the_limit():
        if request.path == '/auth/login':
            raise TooManyRequests()
    limits.before_request_funcs[None].insert(0, over_the_limit)
    try:
        yield limits
    finally:
        limits.before_request_funcs[None].remove(over_the_limit)


def test_a_429_made_before_the_storefront_is_resolved_is_still_the_onions(refused_first):
    rewritten = []

    def recording(body, storefront):
        rewritten.append(storefront.domain)
        return body
    with refused_first.app_context(), patch('app.storefront.rewrite_links', side_effect=recording):
        refused = onion_get(refused_first.test_client(), '/auth/login')
    assert refused.status_code == 429
    assert refused.headers['Content-Security-Policy'] == ONION_POLICY_WITHOUT_NONCE
    assert rewritten == ['abc.onion']
    with refused_first.app_context():
        clearnet = refused_first.test_client().get('/auth/login', base_url=CLEARNET_URL)
    assert clearnet.status_code == 429
    assert 'Content-Security-Policy' not in clearnet.headers
    with refused_first.app_context():   # an unregistered host is still refused as one, never given a storefront
        assert refused_first.test_client().get('/auth/login', base_url='https://unknown.example.org').status_code == 429
