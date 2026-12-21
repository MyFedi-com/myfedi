"""The bot challenge (app/anoobis.py): a signed challenge, its proof checked on the server, and a signed pass cookie.

Before it, the challenge page solved a puzzle nobody checked and set `anoobis3=ok` itself, and `check_anoobis` only
asked whether the cookie existed: any client could send the cookie and skip the work.
"""
import re
from hashlib import sha256
from http.cookies import SimpleCookie
from unittest.mock import patch

import pytest
from flask import g
from flask_login import login_user, logout_user

import app.anoobis as anoobis
from app import db
from app.models import Site
from tests.conftest import forget_login
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_user

pytestmark = pytest.mark.usefixtures('site')

DESKTOP = 'Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0'
PHONE = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1'
# The shared vector: tests/js/anoobis.test.mjs (and onion_pow.test.mjs) find the same nonce in the browser's solver.
SHARED_SALT = '00112233445566778899aabbccddeeff'
SHARED_BITS = 12
SHARED_NONCE = '11y'


@pytest.fixture
def on(app, monkeypatch):
    monkeypatch.setitem(app.config, 'ANOOBIS', True)
    monkeypatch.setitem(app.config, 'ANOOBIS_DIFFICULTY_DESKTOP', 12)
    monkeypatch.setitem(app.config, 'ANOOBIS_DIFFICULTY_MOBILE', 4)
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    g.site = site
    forget_login()
    return app


def context(app, user_agent=DESKTOP, cookie=None, path='/modlog'):
    headers = {'User-Agent': user_agent}
    if cookie is not None:
        headers['Cookie'] = f'{anoobis.COOKIE}={cookie}'
    return app.test_request_context(path, headers=headers)


def signed(salt, body):
    return anoobis._serializer(salt).dumps(body)


def solve(salt, bits):
    nonce = 0
    while anoobis.leading_zero_bits(sha256(f'{salt}:{nonce:x}'.encode()).digest()) < bits:
        nonce += 1
    return f'{nonce:x}'


# --- the proof ---------------------------------------------------------------------------------------------------------

def test_the_shared_vector(on):
    with context(on):
        token = signed(anoobis.CHALLENGE_SALT, {'salt': SHARED_SALT, 'bits': SHARED_BITS})
        assert anoobis.verify(token, SHARED_NONCE)
        assert not anoobis.verify(token, '11x')


def test_leading_zero_bits():
    assert anoobis.leading_zero_bits(bytes([0x80] + [0] * 31)) == 0
    assert anoobis.leading_zero_bits(bytes([0, 0x0f] + [0xff] * 30)) == 12
    assert anoobis.leading_zero_bits(bytes(32)) == 256


def test_a_challenge_is_signed_with_the_browsers_difficulty(on):
    with context(on):
        desktop = anoobis.issue_challenge()
    with context(on, user_agent=PHONE):
        phone = anoobis.issue_challenge()
    assert (desktop.bits, phone.bits) == (12, 4)
    assert re.fullmatch(r'[0-9a-f]{32}', desktop.salt) and desktop.salt != phone.salt
    with context(on):
        assert anoobis._load(anoobis.CHALLENGE_SALT, desktop.token, 60) == {'salt': desktop.salt, 'bits': 12}


@pytest.mark.parametrize('configured, bits', [(-3, 0), (30, anoobis.MAX_BITS), ('9', 9)])
def test_the_difficulty_is_held_in_range(on, monkeypatch, configured, bits):
    monkeypatch.setitem(on.config, 'ANOOBIS_DIFFICULTY_DESKTOP', configured)
    with context(on):
        assert anoobis.difficulty() == bits


def test_a_solved_challenge_verifies(on):
    with context(on):
        challenge = anoobis.issue_challenge()
        assert anoobis.verify(challenge.token, solve(challenge.salt, challenge.bits))


@pytest.mark.parametrize('nonce', [None, 7, '', 'no-dashes', 'x' * 33])
def test_a_nonce_of_the_wrong_shape_is_refused(on, nonce):
    with context(on):
        assert not anoobis.verify(anoobis.issue_challenge().token, nonce)


@pytest.mark.parametrize('body', [['salt'], {'bits': 0}, {'salt': 1, 'bits': 0}, {'salt': 'x', 'bits': '0'},
                                  {'salt': 'x', 'bits': True}, {'salt': 'x'}])
def test_a_challenge_body_of_the_wrong_shape_is_refused(on, monkeypatch, body):
    monkeypatch.setitem(on.config, 'ANOOBIS_DIFFICULTY_DESKTOP', 0)
    with context(on):
        assert not anoobis.verify(signed(anoobis.CHALLENGE_SALT, body), '0')


def test_a_forged_altered_or_oversized_challenge_is_refused(on, monkeypatch):
    monkeypatch.setitem(on.config, 'ANOOBIS_DIFFICULTY_DESKTOP', 0)
    with context(on):
        good = signed(anoobis.CHALLENGE_SALT, {'salt': 'x', 'bits': 0})
        assert anoobis.verify(good, '0')
        assert not anoobis.verify(good[:-2] + ('AA' if not good.endswith('AA') else 'BB'), '0')
        assert not anoobis.verify(signed(anoobis.PASS_SALT, {'salt': 'x', 'bits': 0}), '0')   # another salt's
        assert not anoobis.verify(None, '0')
        assert not anoobis.verify('x' * (anoobis.MAX_TOKEN_LENGTH + 1), '0')


def test_a_stale_challenge_is_refused(on):
    with context(on):
        with patch.object(anoobis, '_now', return_value=1_000_000):
            challenge = anoobis.issue_challenge()
        nonce = solve(challenge.salt, challenge.bits)
        with patch.object(anoobis, '_now', return_value=1_000_000 + anoobis.CHALLENGE_MAX_AGE):
            assert anoobis.verify(challenge.token, nonce)
        with patch.object(anoobis, '_now', return_value=1_000_000 + anoobis.CHALLENGE_MAX_AGE + 1):
            assert not anoobis.verify(challenge.token, nonce)


def test_a_phones_challenge_does_not_pass_from_a_desktop(on):
    """The server picks the bits; a phone's easy challenge, solved and then presented by a desktop browser, falls
    short of what the desktop is asked now. So does any challenge once the difficulty is raised."""
    with context(on, user_agent=PHONE):
        phone = anoobis.issue_challenge()
    nonce = solve(phone.salt, phone.bits)
    with context(on, user_agent=PHONE):
        assert anoobis.verify(phone.token, nonce)
    with context(on):
        assert not anoobis.verify(phone.token, nonce)


# --- the pass ---------------------------------------------------------------------------------------------------------

def test_a_signed_pass_lets_a_browser_through_until_it_expires(on):
    with context(on), patch.object(anoobis, '_now', return_value=2_000_000):
        token = anoobis.pass_token()
    with context(on, cookie=token):
        with patch.object(anoobis, '_now', return_value=2_000_000 + anoobis.PASS_MAX_AGE):
            assert anoobis.passed() and not anoobis.challenge_needed()
        with patch.object(anoobis, '_now', return_value=2_000_000 + anoobis.PASS_MAX_AGE + 1):
            assert not anoobis.passed() and anoobis.challenge_needed()


@pytest.mark.parametrize('cookie', [None, 'ok', 'solved'])
def test_no_pass_or_one_not_signed_here_is_challenged(on, cookie):
    with context(on, cookie=cookie):
        assert not anoobis.passed()
        assert anoobis.challenge_needed()


def test_a_pass_from_another_salt_is_refused(on):
    with context(on):
        token = signed(anoobis.CHALLENGE_SALT, 1)
    with context(on, cookie=token):
        assert not anoobis.passed()


# --- who is challenged ------------------------------------------------------------------------------------------------

def test_nobody_is_challenged_while_it_is_off(on, monkeypatch):
    monkeypatch.setitem(on.config, 'ANOOBIS', False)
    with context(on):
        assert not anoobis.challenge_needed()


def test_a_signed_in_member_is_not_challenged(on):
    user = make_user(make_instance('test.piefed.local'), 'reader', local=True)
    db.session.commit()
    with context(on):
        login_user(user)
        assert not anoobis.challenge_needed()
        logout_user()
        assert anoobis.challenge_needed()


def test_an_onion_visitor_is_not_challenged(on):
    """Tor Browser's safer modes run no script, so the onion would be closed to them."""
    with context(on), patch('app.anoobis.is_onion_request', return_value=True):
        assert not anoobis.challenge_needed()


@pytest.mark.parametrize('user_agent', [
    'http.rb/5.2.0 (Mastodon/4.3.2; +https://mastodon.example/)', 'Lemmy/0.19.5; +https://lemmy.example',
    'Misskey/2024.10.1 (https://misskey.example)', 'GoToSocial/0.17.0 (+https://gts.example)',
    'Catodon/24.10.0 (https://catodon.example)', 'CherryPick/4.11.1 (https://cherrypick.example)',
    'Foundkey/13.0.0 (https://foundkey.example)', 'Cutiekey/2024.5.0 (https://cutiekey.example)',
    'Mozilla/5.0 (compatible; Bluesky Cardyb/1.1; +mailto:support@bsky.app)',
    'Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)',
    'facebookexternalhit/1.1', 'TelegramBot (like TwitterBot)', 'Slackbot-LinkExpanding 1.0',
])
def test_link_previews_and_search_engines_are_not_challenged(on, user_agent):
    with context(on, user_agent=user_agent):
        assert not anoobis.challenge_needed()


@pytest.mark.parametrize('user_agent', [DESKTOP, PHONE, '', 'curl/8.5.0', 'python-requests/2.32.3'])
def test_others_are_challenged(on, user_agent):
    with context(on, user_agent=user_agent):
        assert anoobis.challenge_needed()


# --- the routes -------------------------------------------------------------------------------------------------------

def _set_cookie(response):
    cookie = SimpleCookie()
    for header in response.headers.getlist('Set-Cookie'):
        cookie.load(header)
    return cookie, response.headers.getlist('Set-Cookie')


def test_a_browser_solves_the_challenge_and_reads_on(on):
    """The whole round: the guarded page sends it to the challenge, the answer gets the pass, and the page opens."""
    client = on.test_client()
    first = client.get('/modlog', headers={'User-Agent': DESKTOP})
    assert first.status_code == 302 and first.headers['Location'] == '/anoobis?next=/modlog'

    html = client.get(first.headers['Location'], headers={'User-Agent': DESKTOP}).get_data(as_text=True)
    token = re.search(r'data-token="([^"]+)"', html).group(1)
    salt = re.search(r'data-salt="([^"]+)"', html).group(1)
    bits = int(re.search(r'data-bits="([^"]+)"', html).group(1))

    answer = client.get('/anoobis/pass', query_string={'token': token, 'nonce': solve(salt, bits), 'next': '/modlog'},
                        headers={'User-Agent': DESKTOP})
    assert answer.status_code == 302 and answer.headers['Location'] == '/modlog'
    cookie, headers = _set_cookie(answer)
    morsel = cookie[anoobis.COOKIE]
    assert morsel['httponly'] and morsel['samesite'] == 'Lax'
    assert int(morsel['max-age']) == anoobis.PASS_MAX_AGE
    with on.test_request_context('/', headers={'Cookie': f'{anoobis.COOKIE}={morsel.value}'}):
        assert anoobis.passed()

    assert client.get('/modlog', headers={'User-Agent': DESKTOP}).status_code == 200


def test_a_wrong_answer_gets_a_fresh_challenge_and_no_cookie(on):
    client = on.test_client()
    with on.test_request_context('/', headers={'User-Agent': DESKTOP}):
        challenge = anoobis.issue_challenge()
    wrong = next(str(n) for n in range(10_000)
                 if anoobis.leading_zero_bits(sha256(f'{challenge.salt}:{n}'.encode()).digest()) < challenge.bits)
    answer = client.get('/anoobis/pass', query_string={'token': challenge.token, 'nonce': wrong, 'next': '/c/news'},
                        headers={'User-Agent': DESKTOP})
    assert answer.status_code == 302 and answer.headers['Location'] == '/anoobis?next=/c/news'
    assert not answer.headers.getlist('Set-Cookie') or anoobis.COOKIE not in _set_cookie(answer)[0]


def test_an_answer_without_next_goes_home(on, monkeypatch):
    monkeypatch.setitem(on.config, 'ANOOBIS_DIFFICULTY_DESKTOP', 0)
    with on.test_request_context('/'):
        token = signed(anoobis.CHALLENGE_SALT, {'salt': 'x', 'bits': 0})
    answer = on.test_client().get('/anoobis/pass', query_string={'token': token, 'nonce': '0'})
    assert answer.status_code == 302 and answer.headers['Location'] == '/'


@pytest.mark.parametrize('next_value', ['https://evil.test/', '//evil.test/x', '/\\evil.test', 'javascript:alert(1)'])
def test_an_answer_with_an_unsafe_next_is_refused(on, monkeypatch, next_value):
    monkeypatch.setitem(on.config, 'ANOOBIS_DIFFICULTY_DESKTOP', 0)
    with on.test_request_context('/'):
        token = signed(anoobis.CHALLENGE_SALT, {'salt': 'x', 'bits': 0})
    answer = on.test_client().get('/anoobis/pass', query_string={'token': token, 'nonce': '0', 'next': next_value})
    assert answer.status_code == 403
    assert not answer.headers.getlist('Set-Cookie') or anoobis.COOKIE not in _set_cookie(answer)[0]


def test_the_pass_cookie_is_secure_on_https(on, monkeypatch):
    monkeypatch.setitem(on.config, 'ANOOBIS_DIFFICULTY_DESKTOP', 0)
    with on.test_request_context('/'):
        token = signed(anoobis.CHALLENGE_SALT, {'salt': 'x', 'bits': 0})
    with patch('app.main.routes.cookie_secure', return_value=True):
        answer = on.test_client().get('/anoobis/pass', query_string={'token': token, 'nonce': '0', 'next': '/'})
    assert _set_cookie(answer)[0][anoobis.COOKIE]['secure']


@pytest.fixture
def thread(on):
    local = make_instance('test.piefed.local')
    author = make_user(local, 'author', local=True)
    community = make_community('news')
    post = make_post(community, author, 'https://test.piefed.local/post/1')
    reply = make_post_reply(post, author)
    db.session.commit()
    return post, reply


@pytest.mark.parametrize('path', ['/post/{post}/options_menu', '/post/{post}/True/options_menu',
                                  '/post/{post}/comment/{reply}/options_menu', '/post/{post}/embed_code'])
def test_the_fragments_crawlers_follow_are_challenged(on, thread, path):
    """Most of a proxy-rotating crawler's requests were these menus: their URLs are in the page's hx-get, which it
    follows as links. A browser with a pass gets them as before."""
    post, reply = thread
    url = path.format(post=post.id, reply=reply.id)
    client = on.test_client()
    refused = client.get(url, headers={'User-Agent': DESKTOP})
    assert refused.status_code == 302 and refused.headers['Location'] == f'/anoobis?next={url}'
    with on.test_request_context('/'):
        token = anoobis.pass_token()
    client.set_cookie(anoobis.COOKIE, token, domain=on.config['SERVER_NAME'])
    assert client.get(url, headers={'User-Agent': DESKTOP}).status_code == 200
