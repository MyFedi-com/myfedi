"""No log line or error email connects anyone to onion activity, and the app writes no log file.

Clearnet output keeps its details: the fail2ban lines are pinned exactly, because fail2ban matches them, and a
clearnet error mail carries its message and its source lines.
"""
import logging
import os
import sys
from logging.handlers import RotatingFileHandler, SMTPHandler
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from redis.exceptions import RedisError

from app import create_app
from app.mail_transport import ErrorMailHandler
from app.storefront import primary_domain
from app.auth.util import sync_user_with_ldap
from app.log_scrub import ONION_EXCEPTION_MESSAGE, OnionScrubFilter, drop_onion_event
from app.onion_store import read_other_store
from app.utils import log_login_failure, log_probe_refused, log_register_attempt
from tests.conftest import TestConfig
from tests.test_login_failure_log import CLEARNET, clearnet_login, failures, only_failure
from tests.test_onion_guard_limits import LOGIN, PASSWORD, a_session, login_form, onion_context, onion_get, onion_post, proof_given, web_login

SECRET = 'alice-secret-name'
ERROR_PATH = '/some/path?token=hunter2'


@pytest.fixture
def restores_the_shared_logger():
    """For a test that calls create_app, which adds handlers to the process-wide `app` logger: removes and closes them
    after.
    """
    logger = logging.getLogger('app')
    before = list(logger.handlers)
    yield
    for handler in list(logger.handlers):
        if handler not in before:
            logger.removeHandler(handler)
            handler.close()


@pytest.fixture
def mail_handler(app):
    """The mails sent for `app`'s errors, as text: an SMTPHandler with create_app's filter, its emit replaced by a
    capture.
    """
    sent = []
    handler = SMTPHandler(mailhost=('localhost', 25), fromaddr='a@example.com', toaddrs=['b@example.com'],
                          subject='PieFed error')
    handler.setLevel(logging.ERROR)
    handler.addFilter(OnionScrubFilter())
    handler.emit = lambda record: sent.append(handler.format(record))
    app.logger.addHandler(handler)
    yield sent
    app.logger.removeHandler(handler)


def raise_in(app, context, message=f'no such user {SECRET}'):
    """Log an exception naming a user from within `context`, as Flask does for a failed request."""
    with context:
        try:
            raise ValueError(message)
        except ValueError:
            app.log_exception(sys.exc_info())


def test_onion_login_failure_writes_no_log_line(app, onion_guard_limits_alice, ldap_off, caplog):
    client = app.test_client()
    a_session(client)
    web_login(client, 'alice', 'a wrong password')
    assert failures(caplog) == []
    assert [r for r in caplog.records if r.name == 'app'] == []     # nor a scrubbed stand-in that still says "onion"


def test_onion_register_and_probe_write_no_log_line(app, onion_guard_limits_onion, caplog):
    client = app.test_client()
    a_session(client)
    onion_post(client, '/auth/register', data={})
    onion_get(client, '/.env')
    assert [r for r in caplog.records if r.name == 'app'] == []


def test_clearnet_fail2ban_lines_are_byte_identical(app, caplog):
    with app.test_request_context('/', environ_base=CLEARNET):
        log_login_failure()
        log_register_attempt()
        log_probe_refused()
    assert [r.getMessage() for r in caplog.records] == [
        'auth: login failed ip=203.0.113.9',
        'auth: register attempt ip=203.0.113.9',
        'scan: probe refused ip=203.0.113.9',
    ]


def test_onion_error_mail_has_no_path_host_query_user_or_message(app, onion_guard_limits_onion, mail_handler):
    raise_in(app, onion_context(app, ERROR_PATH))
    assert len(mail_handler) == 1
    mail = mail_handler[0]
    for leaked in (SECRET, 'hunter2', 'some/path', 'abc.onion', 'no such user', 'raise ValueError'):
        assert leaked not in mail
    assert 'ValueError' in mail
    assert ONION_EXCEPTION_MESSAGE in mail
    assert 'test_onion_logging.py' in mail and 'in raise_in' in mail    # app frames stay: file, line, function
    assert 'Exception on /some' not in mail


def test_onion_error_goes_to_every_handler_scrubbed(app, onion_guard_limits_onion, caplog):
    raise_in(app, onion_context(app, ERROR_PATH))
    text = caplog.text
    assert SECRET not in text and 'hunter2' not in text and 'abc.onion' not in text
    assert ONION_EXCEPTION_MESSAGE in text


def test_clearnet_error_mail_unchanged(app, mail_handler):
    raise_in(app, app.test_request_context(ERROR_PATH, environ_base=CLEARNET))
    mail = mail_handler[0]
    assert 'Exception on /some/path [GET]' in mail
    assert f'ValueError: no such user {SECRET}' in mail
    assert 'raise ValueError(message)' in mail


def test_an_onion_error_without_an_exception_is_generic(app, onion_guard_limits_onion, mail_handler):
    with onion_context(app):
        app.logger.error('failed for %s', SECRET)
    assert mail_handler == ['error on an onion request']


def test_the_filter_is_idempotent_and_passes_clearnet_and_non_request_records(app, onion_guard_limits_onion):
    scrub = OnionScrubFilter()
    record = logging.LogRecord('app', logging.ERROR, __file__, 1, 'plain %s', ('x',), None)
    assert scrub.filter(record) is True and (record.msg, record.args) == ('plain %s', ('x',))
    with app.test_request_context('/', environ_base=CLEARNET):
        assert scrub.filter(record) is True and record.msg == 'plain %s'
    with onion_context(app):
        assert scrub.filter(record) is True and record.msg == 'error on an onion request'
        assert scrub.filter(record) is True and record.msg == 'error on an onion request'


def test_onion_safe_records_pass_unchanged(app, onion_guard_limits_onion):
    record = logging.LogRecord('app', logging.WARNING, __file__, 1, 'onion store unavailable', (), None)
    record.onion_safe = True
    with onion_context(app):
        assert OnionScrubFilter().filter(record) is True
    assert record.msg == 'onion store unavailable'


def test_an_unavailable_onion_store_line_names_no_user_ip_or_path(app, caplog):

    def broken(_client):
        raise RedisError('Error connecting to /run/redis/onion.sock for alice at 203.0.113.9')

    with app.test_request_context('/u/alice', environ_base=CLEARNET), \
            patch('app.onion_store.onion_configured', return_value=True):
        read_other_store(broken, 0)
    lines = [r.getMessage() for r in caplog.records if 'onion store' in r.getMessage()]
    assert lines and all('alice' not in line and '203.0.113.9' not in line and '/' not in line for line in lines)


def test_ldap_sync_failure_on_the_onion_names_no_user(app, onion_guard_limits_onion, caplog):
    user = SimpleNamespace(user_name=SECRET, email='x@example.com', home_domain=primary_domain)
    with patch('app.auth.util.sync_user_to_ldap', side_effect=RuntimeError(f'bind failed for {SECRET}')), \
            onion_context(app):
        sync_user_with_ldap(user, 'pw')
    assert SECRET not in caplog.text
    with patch('app.auth.util.sync_user_to_ldap', side_effect=RuntimeError('bind failed')), \
            app.test_request_context('/', environ_base=CLEARNET):
        sync_user_with_ldap(user, 'pw')
    assert f'LDAP sync failed for user {SECRET}: bind failed' in caplog.text


def test_no_file_log_handler(restores_the_shared_logger, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    create_app(type('OneOff', (TestConfig,), {}))
    assert not [h for h in logging.getLogger('app').handlers if isinstance(h, RotatingFileHandler)]
    assert not os.path.exists(tmp_path / 'logs')


def test_the_app_factory_attaches_the_scrub_to_the_mail_handler(restores_the_shared_logger):
    config = type('OneOff', (TestConfig,), {'MAIL_SERVER': 'localhost', 'MAIL_PORT': 25, 'ERRORS_TO': 'b@example.com',
                                            'MAIL_FROM': 'a@example.com'})
    create_app(config)
    mail = [h for h in logging.getLogger('app').handlers if isinstance(h, SMTPHandler)]
    assert mail and all(any(isinstance(f, OnionScrubFilter) for f in h.filters) for h in mail)


def test_sentry_drops_an_event_of_an_onion_request(app, onion_guard_limits_onion):
    with onion_context(app):
        assert drop_onion_event({'message': 'x'}, {}) is None


def test_sentry_passes_a_clearnet_event_unchanged(app):
    event = {'message': 'x'}
    with app.test_request_context('/', environ_base=CLEARNET):
        assert drop_onion_event(event, {}) is event
    assert drop_onion_event(event, {}) is event      # outside a request, as in a Celery worker


def test_the_factory_wires_the_sentry_filter_in(restores_the_shared_logger):
    with patch('app.sentry_sdk.init') as init:
        create_app(type('OneOff', (TestConfig,), {'SENTRY_DSN': 'https://key@sentry.example/1'}))
    assert init.call_args.kwargs['before_send'] is drop_onion_event


class FakeSMTP:
    """smtplib.SMTP with no network: the handler's own emit builds its message and hands it here."""
    sent = []

    def __init__(self, *args, **kwargs):
        pass

    def starttls(self, *args, **kwargs):
        pass

    def login(self, *args, **kwargs):
        pass

    def send_message(self, message, *args, **kwargs):
        self.sent.append(message)

    def quit(self):
        pass


@pytest.fixture
def factory_mail(restores_the_shared_logger, onion_guard_limits_onion, monkeypatch):
    """An app built by the real create_app with ERRORS_TO and the onion proxy set, with a route that fails with a
    message naming a user and a URL; and a callable giving the bodies of the mails its own error mailer sent.
    """
    FakeSMTP.sent = []
    monkeypatch.setattr('smtplib.SMTP', FakeSMTP)
    monkeypatch.setattr('smtplib.SMTP_SSL', FakeSMTP)   # MAIL_USE_TLS unset is implicit TLS
    config = type('Mailing', (TestConfig,), {
        'MAIL_SERVER': 'mail.example.org', 'MAIL_PORT': 25, 'ERRORS_TO': 'ops@example.org',
        'MAIL_FROM': 'piefed@example.org', 'ONION_PROXY_IP': '10.89.0.2', 'PROPAGATE_EXCEPTIONS': False})
    factory_app = create_app(config)
    [handler] = [h for h in factory_app.logger.handlers if isinstance(h, SMTPHandler)]
    assert handler.emit.__func__ is ErrorMailHandler.emit

    @factory_app.route('/boom')
    def boom():
        raise ValueError(f'no such user {SECRET} at https://example.org/u/{SECRET}')

    def bodies():
        return [message.get_content() for message in FakeSMTP.sent]

    return factory_app, bodies


def test_the_factorys_error_mail_for_an_onion_request_carries_no_request_details(factory_mail):
    factory_app, bodies = factory_mail
    response = onion_get(factory_app.test_client(), '/boom?token=hunter2')
    assert response.status_code == 500
    [mail] = bodies()
    for leaked in (SECRET, 'hunter2', '/boom', 'abc.onion', 'example.org/u', 'no such user', 'raise ValueError'):
        assert leaked not in mail
    assert 'ValueError' in mail
    assert 'in boom' in mail and 'test_onion_logging.py' in mail      # the class and the app frames stay


def test_the_factorys_error_mail_for_a_clearnet_request_is_flasks_own(factory_mail):
    factory_app, bodies = factory_mail
    factory_app.test_client().get('/boom?token=hunter2', environ_base=CLEARNET)
    [mail] = bodies()
    assert 'Exception on /boom [GET]' in mail
    assert f'ValueError: no such user {SECRET} at https://example.org/u/{SECRET}' in mail
    assert 'raise ValueError' in mail
