"""A failed credential check logs `auth: login failed ip=<ip>` once, at WARNING, for fail2ban on the host.

That covers web login, API login and verify_credentials, whether the account is unknown, the password is wrong or the
directory bind failed. The line holds neither the user name nor the email. Nothing is logged when no password was
checked (a refused proof of work, a visible wait, the session redirect) or when a banned account's password was right.
The onion never logs, because its requests share the proxy's address and no ban could act on one.
"""
import logging
from unittest.mock import patch

import pytest
from werkzeug.exceptions import HTTPException

from app import db
from app.auth.util import validate_user_login  # find_user never returns a deleted row
from app.models import SiteDomain, User
from app.shared.auth import api_log_user_in
from app.utils import log_login_failure
from app.api.alpha.utils.user import post_user_verify_credentials
from tests.test_onion_guard_limits import FROM_CADDY, LOGIN, PASSWORD, a_session, account_failures, login_form, onion_context, onion_post, proof_given, typed_failures, web_login

CLEARNET = {'REMOTE_ADDR': '203.0.113.9'}
LINE = 'auth: login failed ip='


def failures(caplog):
    return [r for r in caplog.records if r.getMessage().startswith('auth: login failed')]


def only_failure(caplog, ip):
    """Checks for exactly one line, naming `ip`, with nothing that was typed in any part of the record."""
    found = failures(caplog)
    assert len(found) == 1
    record = found[0]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == LINE + ip
    everything = repr((record.msg, record.args, record.__dict__))
    for secret in ('alice', 'bob', 'ghost', 'example.com', PASSWORD):
        assert secret not in everything


@pytest.fixture(autouse=True)
def captured(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


def clearnet_login(app, user_name, password):
    return app.test_client().post('/auth/login', data={'user_name': user_name, 'password': password, **LOGIN},
                                  environ_base=CLEARNET)


def test_failed_login_logs_ip_not_username(app, onion_guard_limits_alice, ldap_off, caplog):
    clearnet_login(app, 'alice@abc.onion', 'a wrong password')
    only_failure(caplog, '203.0.113.9')


def test_an_unknown_user_logs(app, onion_guard_limits_alice, ldap_off, caplog):
    clearnet_login(app, 'ghost', PASSWORD)
    only_failure(caplog, '203.0.113.9')


def test_an_email_typed_with_a_wrong_password_logs(app, onion_guard_limits_alice, ldap_off, caplog):
    clearnet_login(app, 'alice@example.com', 'a wrong password')
    only_failure(caplog, '203.0.113.9')


def test_a_correct_password_logs_nothing(app, onion_guard_limits_alice, ldap_off, caplog):
    response = clearnet_login(app, 'alice@abc.onion', PASSWORD)
    assert response.status_code == 302 and not response.headers['Location'].endswith('/auth/login')
    assert failures(caplog) == []


def test_a_correct_password_for_a_banned_account_logs_nothing(app, onion_guard_limits_alice, ldap_off, caplog):
    onion_guard_limits_alice.banned = True
    db.session.commit()
    clearnet_login(app, 'alice@abc.onion', PASSWORD)
    assert failures(caplog) == []


def test_a_deleted_account_logs(app, onion_guard_limits_alice, ldap_off, caplog):
    onion_guard_limits_alice.deleted = True
    with app.test_request_context('/', environ_base=CLEARNET):
        assert validate_user_login(onion_guard_limits_alice, PASSWORD, '203.0.113.9') is False
    only_failure(caplog, '203.0.113.9')


def test_a_failed_bind_and_a_wrong_local_password_log_once(app, onion_guard_limits_alice, directory, caplog):
    # the directory's domain
    onion_guard_limits_alice.site_domain_id = SiteDomain.query.filter_by(domain='test.piefed.local').first().id
    db.session.commit()
    clearnet_login(app, 'alice', 'a wrong password')
    assert directory.call_count == 1
    only_failure(caplog, '203.0.113.9')


def test_a_failed_bind_for_an_unknown_name_logs_once(app, onion_guard_limits_alice, directory, caplog):
    clearnet_login(app, 'ghost', 'a wrong password')
    only_failure(caplog, '203.0.113.9')


def test_a_good_bind_logs_nothing(app, onion_guard_limits_alice, directory, caplog):
    clearnet_login(app, 'alice@abc.onion', PASSWORD)
    assert failures(caplog) == []


def test_an_onion_failure_writes_no_line(app, onion_guard_limits_alice, ldap_off, caplog):
    client = app.test_client()
    a_session(client)
    web_login(client, 'alice', 'a wrong password')
    assert failures(caplog) == []


def test_an_onion_unknown_user_writes_no_line(app, onion_guard_limits_alice, ldap_off, caplog):
    client = app.test_client()
    a_session(client)
    web_login(client, 'ghost', 'a wrong password')
    assert failures(caplog) == []


@pytest.mark.parametrize('typed, password', [('alice', 'a wrong password'), ('alice', PASSWORD)],
                         ids=['wrong', 'hidden-refusal-of-the-right-one'])
def test_the_hidden_refusal_logs_as_a_wrong_password_does(app, onion_guard_limits_alice, ldap_off, redis_double, onion_guard_limits_clock, caplog,
                                                          typed, password):
    account_failures(onion_guard_limits_alice.id, 6)
    client = app.test_client()
    a_session(client)
    web_login(client, typed, password)
    assert failures(caplog) == []


def test_the_hidden_refusal_with_a_directory_logs_once(app, onion_guard_limits_alice, directory, redis_double, onion_guard_limits_clock, caplog):
    account_failures(onion_guard_limits_alice.id, 6)
    client = app.test_client()
    a_session(client)
    web_login(client, 'alice', PASSWORD)
    assert failures(caplog) == []


def test_a_visible_wait_refusal_logs_nothing(app, onion_guard_limits_alice, ldap_off, redis_double, onion_guard_limits_clock, caplog):
    typed_failures('alice', 6)
    client = app.test_client()
    a_session(client)
    web_login(client, 'alice', PASSWORD)
    assert 'Please try again' in ' '.join(m for _, m in _flashes(client))
    assert failures(caplog) == []


def _flashes(client):
    with client.session_transaction(base_url='http://abc.onion') as stored:
        return stored.get('_flashes', [])


def test_a_refused_proof_logs_nothing(app, onion_guard_limits_alice, ldap_off, caplog, monkeypatch):
    monkeypatch.setattr('app.auth.routes.onion_proof_refused', lambda form: True)
    client = app.test_client()
    a_session(client)
    web_login(client, 'alice', 'a wrong password')
    assert failures(caplog) == []


def test_the_session_first_redirect_logs_nothing(app, onion_guard_limits_alice, ldap_off, caplog):
    response = app.test_client().get('/auth/login', base_url='http://abc.onion',
                                     headers={'X-PieFed-Via': 'onion'}, environ_base=FROM_CADDY)
    assert response.status_code == 303
    assert failures(caplog) == []


def test_api_login_logs_a_wrong_password(app, onion_guard_limits_alice, ldap_off, caplog):
    with app.test_request_context('/', environ_base=CLEARNET):
        with pytest.raises(Exception, match='incorrect_login'):
            api_log_user_in({'username': 'alice', 'password': 'a wrong password'})
    only_failure(caplog, '203.0.113.9')


def test_api_login_logs_an_unknown_user(app, onion_guard_limits_alice, ldap_off, caplog):
    with app.test_request_context('/', environ_base=CLEARNET):
        with pytest.raises(Exception, match='incorrect_login'):
            api_log_user_in({'username': 'ghost', 'password': PASSWORD})
    only_failure(caplog, '203.0.113.9')


def test_api_login_logs_nothing_for_a_banned_account_with_the_right_password(app, onion_guard_limits_alice, ldap_off, caplog):
    onion_guard_limits_alice.banned = True
    db.session.commit()
    with app.test_request_context('/', environ_base=CLEARNET):
        with pytest.raises(Exception, match='incorrect_login'):
            api_log_user_in({'username': 'alice@abc.onion', 'password': PASSWORD})
    assert failures(caplog) == []


def test_api_login_hidden_refusal_writes_no_line(app, onion_guard_limits_alice, ldap_off, redis_double, onion_guard_limits_clock, caplog):
    account_failures(onion_guard_limits_alice.id, 6)
    with onion_context(app):
        with pytest.raises(Exception, match='incorrect_login'):
            api_log_user_in({'username': 'alice', 'password': PASSWORD})
    assert failures(caplog) == []


def test_verify_credentials_logs_a_wrong_password(app, onion_guard_limits_alice, caplog):
    with app.test_request_context('/', environ_base=CLEARNET):
        with pytest.raises(BlockingIOError):
            post_user_verify_credentials({'username': 'alice', 'password': 'a wrong password'})
    only_failure(caplog, '203.0.113.9')


def test_verify_credentials_logs_an_unknown_user(app, onion_guard_limits_alice, caplog):
    with app.test_request_context('/', environ_base=CLEARNET):
        with pytest.raises(BlockingIOError):
            post_user_verify_credentials({'username': 'ghost', 'password': PASSWORD})
    only_failure(caplog, '203.0.113.9')


def test_verify_credentials_writes_no_line_for_a_hidden_refusal(app, onion_guard_limits_alice, redis_double, onion_guard_limits_clock, caplog):
    account_failures(onion_guard_limits_alice.id, 6)
    with onion_context(app):
        with pytest.raises(BlockingIOError):
            post_user_verify_credentials({'username': 'alice', 'password': PASSWORD})
    assert failures(caplog) == []


def test_verify_credentials_logs_nothing_for_success_or_ban(app, onion_guard_limits_alice, caplog):
    with app.test_request_context('/', environ_base=CLEARNET):
        # alice is the onion's account, so on the clearnet only her full handle names her.
        assert post_user_verify_credentials({'username': 'alice@abc.onion', 'password': PASSWORD}) == {}
        onion_guard_limits_alice.banned = True
        db.session.commit()
        with pytest.raises(BlockingIOError):
            post_user_verify_credentials({'username': 'alice@abc.onion', 'password': PASSWORD})
    assert failures(caplog) == []


def test_verify_credentials_wait_refusal_logs_nothing(app, onion_guard_limits_alice, redis_double, onion_guard_limits_clock, caplog):
    typed_failures('alice', 6)
    with onion_context(app):
        with pytest.raises(HTTPException):
            post_user_verify_credentials({'username': 'alice', 'password': PASSWORD})
    assert failures(caplog) == []


@pytest.mark.parametrize('ip', ['2001:db8::1', '203.0.113.9', 'ABCdef:0.1'])
def test_a_plain_address_is_logged_as_it_is(app, caplog, ip):
    with app.test_request_context('/', environ_base={'REMOTE_ADDR': ip}):
        log_login_failure()
    only_failure(caplog, ip)


@pytest.mark.parametrize('ip', ['1.2.3.4\nauth: login failed ip=5.6.7.8', '1.2.3.4 x', '', '1.2.3.4\r', '::g', None])
def test_an_address_with_anything_else_is_logged_as_invalid(app, caplog, monkeypatch, ip):
    monkeypatch.setattr('app.utils.ip_address', lambda: ip)
    with app.test_request_context('/'):
        log_login_failure()
    only_failure(caplog, 'invalid')
