"""NNTP's AUTHINFO USER/PASS gives no token to an account with two-factor authentication.

NNTP has no field for a second factor, so a token for the password alone would be a way round the code the other
password logins ask for. `_authenticate` asks the shared rule (`app.shared.auth.second_factor_refusal`) with no code,
which refuses such an account in NNTP's auth-rejected answer (481) without counting as a code guess. A wrong password
gets the same refusal whether or not the account has a second factor, so it tells nobody who lacks the password
anything.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pyotp
import pytest

from app import db
from app.models import UserTotpSecret
from app.nntp import server as nntp
from app.nntp.nntpserver import NNTPAuthenticationError, NNTPConnectionHandler
from app.nntp.server import PieFedNNTPServer
from tests.factories import make_user

PASSWORD = 'a-good-password'


def _person(name, two_factor=True):
    """A local account with PASSWORD, and with a second factor unless told otherwise."""
    person = make_user(None, name, local=True)
    person.set_password(PASSWORD)
    db.session.commit()
    if two_factor:
        stored = UserTotpSecret(user_id=person.id)
        stored.set_secret(pyotp.random_base32())
        db.session.add(stored)
        db.session.commit()
    return person


def _login(app, name, password=PASSWORD):
    """The token for this login, or NNTPAuthenticationError."""
    return PieFedNNTPServer.auth_user(SimpleNamespace(_app=app), name, password)


@pytest.fixture(autouse=True)
def _no_user_left():
    """Start and end with nobody signed in on this thread."""
    if hasattr(nntp._tl, 'user_id'):   # another NNTP test on this worker's thread may have signed in
        del nntp._tl.user_id
    yield
    if hasattr(nntp._tl, 'user_id'):
        del nntp._tl.user_id


def test_an_account_with_two_factor_gets_no_token_for_its_right_password(app, api_baseline):
    _person('nntptwofactor')
    with patch('app.auth.util.totp_matched') as guessed:
        with pytest.raises(NNTPAuthenticationError, match='two-factor authentication'):
            _login(app, 'nntptwofactor')
    guessed.assert_not_called()   # no code was offered, so none was tried
    assert getattr(nntp._tl, 'user_id', None) is None


def test_the_refusal_is_not_counted_against_the_code_bucket(app, api_baseline):
    _person('nntpbucket')
    with patch('app.shared.auth.limiter.shared_limit', side_effect=AssertionError('a code guess was counted')):
        with pytest.raises(NNTPAuthenticationError, match='two-factor authentication'):
            _login(app, 'nntpbucket')


def test_a_wrong_password_for_a_two_factor_account_is_the_usual_refusal(app, api_baseline):
    _person('nntpwrong')
    with pytest.raises(NNTPAuthenticationError, match='Invalid username or password'):
        _login(app, 'nntpwrong', 'not the password')


def test_an_account_without_two_factor_still_logs_in(app, api_baseline):
    person = _person('nntpplain', two_factor=False)
    assert _login(app, 'nntpplain').startswith(b'Bearer ')
    assert nntp._tl.user_id == person.id


def test_the_handler_answers_481_and_stays_signed_out(app, api_baseline):
    _person('nntphandler')
    handler = object.__new__(NNTPConnectionHandler)
    handler.server = SimpleNamespace(auth=True, refresh=lambda: None,
                                     auth_user=lambda user, password: _login(app, user, password))
    handler._authed, handler._authed_user, handler._auth_token = False, None, None
    sent = []
    handler.send_lines = sent.extend
    for line in ('AUTHINFO USER nntphandler', f'AUTHINFO PASS {PASSWORD}'):
        handler.data = line
        handler.auth()
    assert sent[0].startswith('381')
    assert sent[1].startswith('481 ') and 'two-factor authentication' in sent[1]
    assert handler._authed is False and handler._auth_token is None
