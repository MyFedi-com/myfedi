"""A login that names no account costs what a wrong password costs, so the response time does not tell a caller which
names have accounts. The same holds for an account with no stored hash (OAuth or LDAP only).

Web login, API login, verify_credentials and NNTP AUTHINFO each run `verify_password_hash(dummy_password_hash(),
password)` in that case. The tests count hash verifications by wrapping werkzeug's `check_password_hash` where
app.models calls it, and compare the answer with a wrong password's.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import app.models as models
from app import db
from app.api.alpha.utils.user import post_user_verify_credentials
from app.models import dummy_password_hash, User
from app.nntp.nntpserver import NNTPAuthenticationError
from app.nntp.server import PieFedNNTPServer
from app.shared.auth import api_log_user_in
from tests.factories import make_user
from tests.test_onion_guard_limits import LOGIN, PASSWORD, a_session, login_form, proof_given, web_login

CLEARNET = {'REMOTE_ADDR': '203.0.113.9'}


def counted():
    """Counts the real password-hash verifications made inside the block."""
    return patch('app.models.check_password_hash', wraps=models.check_password_hash)


def test_the_dummy_hash_uses_set_passwords_method():
    probe = User()
    probe.set_password('anything at all')
    assert dummy_password_hash().split('$')[0] == probe.password_hash.split('$')[0]


def test_the_dummy_hash_is_made_on_first_use_and_kept():
    """Not at import: one scrypt there would cost every process that imports app.models, whether or not it logs anyone
    in.
    """
    dummy_password_hash.cache_clear()
    with patch('app.models.generate_password_hash', wraps=models.generate_password_hash) as made:
        first = dummy_password_hash()
        assert dummy_password_hash() == first
    made.assert_called_once()


def flashed(client, **where):
    with client.session_transaction(**where) as stored:
        return stored.get('_flashes', [])


def clearnet_attempt(app, typed):
    """One web login with a wrong password from a clearnet address: the response and what it flashed."""
    client = app.test_client()
    response = client.post('/auth/login', data={'user_name': typed, 'password': 'a wrong password', **LOGIN},
                           environ_base=CLEARNET)
    return response, flashed(client)


def test_web_login_for_an_unknown_name_verifies_a_hash_and_answers_as_a_wrong_password(app, onion_guard_limits_alice, ldap_off):
    with counted() as verified:
        unknown, unknown_flashes = clearnet_attempt(app, 'ghost')
    verified.assert_called_once_with(dummy_password_hash(), 'a wrong password')

    with counted() as verified:
        wrong, wrong_flashes = clearnet_attempt(app, 'alice')
    verified.assert_called_once()

    assert (unknown.status_code, unknown.headers['Location']) == (wrong.status_code, wrong.headers['Location'])
    assert unknown_flashes == wrong_flashes and unknown_flashes


def test_onion_web_login_for_an_unknown_name_verifies_a_hash_and_answers_as_a_wrong_password(app, onion_guard_limits_alice, ldap_off):
    answers = []
    for typed in ('ghost', 'alice'):
        client = app.test_client()
        a_session(client)
        with counted() as verified:
            response = web_login(client, typed, 'a wrong password')
        verified.assert_called_once()
        answers.append((response.status_code, response.headers['Location'],
                        flashed(client, base_url='http://abc.onion')))
    assert answers[0] == answers[1]


def api_attempt(app, typed):
    """One API login with a wrong password: the type and text of the error it raises."""
    with app.test_request_context('/', environ_base=CLEARNET):
        with pytest.raises(Exception) as raised:
            api_log_user_in({'username': typed, 'password': 'a wrong password'})
    return type(raised.value), str(raised.value)


def test_api_login_for_an_unknown_name_verifies_a_hash_and_answers_as_a_wrong_password(app, onion_guard_limits_alice, ldap_off):
    with counted() as verified:
        unknown = api_attempt(app, 'ghost')
    verified.assert_called_once_with(dummy_password_hash(), 'a wrong password')
    with counted() as verified:
        wrong = api_attempt(app, 'alice')
    verified.assert_called_once()
    assert unknown == wrong == (Exception, 'incorrect_login')


def verify_attempt(app, typed):
    """One verify_credentials call with a wrong password: the text of its error."""
    with app.test_request_context('/', environ_base=CLEARNET):
        with pytest.raises(BlockingIOError) as raised:
            post_user_verify_credentials({'username': typed, 'password': 'a wrong password'})
    return str(raised.value)


@pytest.mark.parametrize('typed', ['ghost', 'ghost@example.com'], ids=['name', 'email'])
def test_verify_credentials_for_an_unknown_name_verifies_a_hash_and_answers_as_a_wrong_password(app, onion_guard_limits_alice, typed):
    with counted() as verified:
        unknown = verify_attempt(app, typed)
    verified.assert_called_once_with(dummy_password_hash(), 'a wrong password')
    with counted() as verified:
        wrong = verify_attempt(app, 'alice')
    verified.assert_called_once()
    assert unknown == wrong


@pytest.fixture(params=[None, ''], ids=['null', 'empty'])
def passwordless(request, onion_guard_limits_alice):
    """bob: an account with no stored hash, beside alice's real one."""
    bob = make_user(onion_guard_limits_alice.instance, 'bob', local=True)
    bob.verified = True
    bob.password_hash = request.param
    db.session.commit()
    return bob


def test_web_login_for_a_passwordless_account_verifies_a_hash_and_answers_as_a_wrong_password(app, passwordless,
                                                                                              ldap_off):
    with counted() as verified:
        none, none_flashes = clearnet_attempt(app, 'bob')
    verified.assert_called_once_with(dummy_password_hash(), 'a wrong password')
    wrong, wrong_flashes = clearnet_attempt(app, 'alice')
    assert (none.status_code, none.headers['Location'], none_flashes) == \
        (wrong.status_code, wrong.headers['Location'], wrong_flashes)


def test_api_login_for_a_passwordless_account_verifies_a_hash_and_answers_as_a_wrong_password(app, passwordless,
                                                                                              ldap_off):
    with counted() as verified:
        none = api_attempt(app, 'bob')
    verified.assert_called_once_with(dummy_password_hash(), 'a wrong password')
    assert none == api_attempt(app, 'alice') == (Exception, 'incorrect_login')


def test_verify_credentials_for_a_passwordless_account_verifies_a_hash_and_answers_as_a_wrong_password(app,
                                                                                                     passwordless):
    with counted() as verified:
        none = verify_attempt(app, 'bob')
    verified.assert_called_once_with(dummy_password_hash(), 'a wrong password')
    assert none == verify_attempt(app, 'alice')


def nntp_attempt(app, typed):
    """One NNTP AUTHINFO with a wrong password: the text of its error."""
    with pytest.raises(NNTPAuthenticationError) as raised:
        PieFedNNTPServer.auth_user(SimpleNamespace(_app=app), typed, 'a wrong password')
    return str(raised.value)


@pytest.mark.parametrize('typed', ['ghost', 'ghost@example.com', 'gh\x00ost'], ids=['name', 'email', 'nul'])
def test_nntp_for_an_unknown_name_verifies_a_hash_and_answers_as_a_wrong_password(app, onion_guard_limits_alice, typed):
    with counted() as verified:
        unknown = nntp_attempt(app, typed)
    verified.assert_called_once_with(dummy_password_hash(), 'a wrong password')
    with counted() as verified:
        wrong = nntp_attempt(app, 'alice')
    verified.assert_called_once()
    assert unknown == wrong == 'Invalid username or password'


def test_nntp_for_a_passwordless_account_verifies_a_hash_and_answers_as_a_wrong_password(app, passwordless):
    with counted() as verified:
        none = nntp_attempt(app, 'bob')
    verified.assert_called_once_with(dummy_password_hash(), 'a wrong password')
    assert none == nntp_attempt(app, 'alice')
