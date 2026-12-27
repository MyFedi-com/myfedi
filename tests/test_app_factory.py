"""`get_locale`, and the branches of `create_app` that depend on configuration.

Every app built here is named 'app', so they all share one logger with the session's app. A test that builds an app
requests `restores_the_shared_logger`: an SMTPHandler left on it would try a real connection at the next logged error,
and MAIL_SUPPRESS_SEND does not stop it, because the handler uses smtplib and not Flask-Mail.
"""
import logging
from unittest.mock import patch

import pytest
from flask import session as flask_session

from app import create_app, get_locale
from app.models import Site
from tests.conftest import TestConfig
from tests.factories import make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def restores_the_shared_logger():
    """Put the 'app' logger back as it was found, even when the test fails."""
    logger = logging.getLogger('app')
    before = list(logger.handlers)
    yield
    for handler in list(logger.handlers):
        if handler not in before:
            logger.removeHandler(handler)
            handler.close()


def _config(**overrides):
    """A TestConfig subclass with the values a branch needs. Built anew for each test, because create_app writes to the
    config it is given.
    """
    return type('OneOffConfig', (TestConfig,), overrides)


def _seed():
    """The first account takes id 1; `alice` is an ordinary one."""
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    alice = make_user(instance, 'alice', local=True)
    return instance, alice


def test_a_signed_in_readers_own_language_wins(app, db_session):
    """It is asked before the session and the request's header, so a chosen language holds wherever the reader signs in.
    """
    from flask_login import login_user
    from app import db

    instance, alice = _seed()
    alice.interface_language = 'de'
    db.session.commit()

    with app.test_request_context('/', headers={'Accept-Language': 'fr'}):
        login_user(alice)

        assert get_locale() == 'de'


def test_a_signed_in_reader_with_no_language_falls_through(app, db_session):
    """Being signed in is not enough: the next source is asked."""
    from flask_login import login_user
    from app import db

    instance, alice = _seed()
    alice.interface_language = None
    db.session.commit()

    with app.test_request_context('/', headers={'Accept-Language': 'fr'}):
        login_user(alice)

        assert get_locale() == 'fr'


def test_the_session_language_is_used_when_nobody_is_signed_in(app, db_session):
    """This is how a visitor's chosen language lasts between requests."""
    _seed()
    with app.test_request_context('/', headers={'Accept-Language': 'fr'}):
        flask_session['ui_language'] = 'es'

        assert get_locale() == 'es'


def test_the_browsers_header_is_used_when_nothing_else_is_set(app, db_session):
    _seed()
    with app.test_request_context('/', headers={'Accept-Language': 'fr,en;q=0.8'}):

        assert get_locale() == 'fr'


@pytest.mark.parametrize('headers', [
    {},
    {'Accept-Language': 'xx-ZZ'},
])
def test_a_request_that_names_no_known_language_gets_english(app, db_session, headers):
    """`best_match` answers None here instead of raising. None passed on as a locale breaks whatever uses it, such as
    the parser for reminder dates.
    """
    _seed()
    with app.test_request_context('/', headers=headers):

        assert get_locale() == 'en'


def test_english_is_the_answer_when_there_is_no_request_at_all(app, db_session):
    """Outside a request `current_user` raises, and scheduled tasks still need a locale."""
    assert get_locale() == 'en'


def test_a_language_the_site_does_not_offer_is_not_chosen(app, db_session):
    """The header is matched against `LANGUAGES`, not taken as it is."""
    _seed()
    assert 'sv' not in app.config['LANGUAGES']
    with app.test_request_context('/', headers={'Accept-Language': 'sv'}):

        assert get_locale() == 'en'


@pytest.mark.parametrize('protocol, expected', [
    ('mixed', 'https://test.piefed.local'),
    ('https', 'https://test.piefed.local'),
    ('http', 'http://test.piefed.local'),
])
def test_the_server_url_is_built_from_the_protocol(restores_the_shared_logger,
                                                   protocol, expected):
    """'mixed' serves the web over http and federates over https. SERVER_URL goes into ActivityPub ids, so it must be
    https there.
    """
    built = create_app(_config(HTTP_PROTOCOL=protocol))

    assert built.config['SERVER_URL'] == expected


def test_sentry_is_initialised_only_when_a_dsn_is_configured(restores_the_shared_logger):
    """sentry_sdk.init is patched: the real one installs global exception hooks and starts a thread."""
    with patch('sentry_sdk.init') as sentry:
        create_app(_config(SENTRY_DSN='https://public@sentry.example/1'))

        assert sentry.call_count == 1
        assert sentry.call_args.kwargs['dsn'] == 'https://public@sentry.example/1'
        assert sentry.call_args.kwargs['enable_tracing'] is False

    with patch('sentry_sdk.init') as sentry:
        create_app(_config(SENTRY_DSN=''))

        assert sentry.call_count == 0


def test_a_missing_secret_key_refuses_to_build_an_app(restores_the_shared_logger):
    """An empty key would let anybody forge a session cookie."""
    with pytest.raises(Exception, match='SECRET_KEY'):
        create_app(_config(SECRET_KEY=''))


@pytest.mark.parametrize('serve_docs, expected_prefix', [
    (True, '/api/alpha'),
    (False, None),
])
def test_the_api_docs_are_served_only_when_asked_for(restores_the_shared_logger,
                                                     serve_docs, expected_prefix):
    built = create_app(_config(SERVE_API_DOCS=serve_docs))

    assert built.config.get('OPENAPI_URL_PREFIX') == expected_prefix
    if serve_docs:
        assert built.config['OPENAPI_SWAGGER_UI_PATH'] == '/swagger'
        assert built.config['API_SPEC_OPTIONS']['security'] == [{'bearerAuth': []}]


@pytest.mark.parametrize('provider, overrides, expected_name', [
    ('google', {'GOOGLE_OAUTH_CLIENT_ID': 'gid', 'GOOGLE_OAUTH_SECRET': 'gsecret'},
     'google'),
    ('mastodon', {'MASTODON_OAUTH_CLIENT_ID': 'mid', 'MASTODON_OAUTH_SECRET': 'msecret',
                  'MASTODON_OAUTH_DOMAIN': 'mastodon.example'}, 'mastodon'),
    ('discord', {'DISCORD_OAUTH_CLIENT_ID': 'did', 'DISCORD_OAUTH_SECRET': 'dsecret'},
     'discord'),
])
def test_each_oauth_provider_is_registered_only_when_configured(
        restores_the_shared_logger, provider, overrides, expected_name):
    """oauth.register is patched: the registry is one object for the whole process, so a real registration would leak
    into later tests.
    """
    with patch('app.oauth.register') as register:
        create_app(_config(**overrides))

    names = [call.kwargs['name'] for call in register.call_args_list]
    assert expected_name in names


def test_no_oauth_provider_is_registered_by_default(restores_the_shared_logger):
    with patch('app.oauth.register') as register:
        create_app(_config())

    assert register.call_args_list == []


def test_the_mastodon_urls_are_built_from_its_domain(restores_the_shared_logger):
    """Its three urls are built from MASTODON_OAUTH_DOMAIN, and a wrong one would send people to another server to
    consent.
    """
    with patch('app.oauth.register') as register:
        create_app(_config(MASTODON_OAUTH_CLIENT_ID='mid', MASTODON_OAUTH_SECRET='s',
                           MASTODON_OAUTH_DOMAIN='mastodon.example'))

    kwargs = next(call.kwargs for call in register.call_args_list
                  if call.kwargs['name'] == 'mastodon')
    assert kwargs['authorize_url'] == 'https://mastodon.example/oauth/authorize'
    assert kwargs['access_token_url'] == 'https://mastodon.example/oauth/token'
    assert kwargs['api_base_url'] == 'https://mastodon.example/api/v1/'


def _mail_handlers(built):
    """The error mailers on the app's logger."""
    from logging.handlers import SMTPHandler

    return [h for h in built.logger.handlers if isinstance(h, SMTPHandler)]


def test_no_error_mailer_without_both_a_server_and_a_recipient(restores_the_shared_logger):
    """Either one alone leaves the handler off, so a half-configured instance has no mailer that fails at its first
    error.
    """
    assert _mail_handlers(create_app(_config(MAIL_SERVER='', ERRORS_TO='e@example.com'))) == []
    assert _mail_handlers(create_app(_config(MAIL_SERVER='smtp.example', ERRORS_TO=''))) == []


@pytest.mark.parametrize('username, password, expects_credentials', [
    ('u', 'p', True),
    ('u', '', True),
    ('', 'p', True),
    ('', '', False),
])
def test_the_mailer_carries_credentials_only_when_one_is_set(
        restores_the_shared_logger, username, password, expects_credentials):
    """The username or the password alone is enough to pass credentials on."""
    built = create_app(_config(MAIL_SERVER='smtp.example', ERRORS_TO='e@example.com',
                               MAIL_USERNAME=username, MAIL_PASSWORD=password))

    handler = _mail_handlers(built)[0]
    if expects_credentials:
        assert handler.username == username
        assert handler.password == password
    else:
        assert handler.username is None


@pytest.mark.parametrize('use_tls', [True, False])
def test_the_mailer_uses_the_member_mail_transport(restores_the_shared_logger, use_tls):
    """Error reports use MAIL_USE_TLS as members' mail does. How each kind is secured is tested in
    tests/test_mail_transport.py.
    """
    from app.mail_transport import ErrorMailHandler

    built = create_app(_config(MAIL_SERVER='smtp.example', ERRORS_TO='e@example.com',
                               MAIL_USE_TLS=use_tls))

    handler = _mail_handlers(built)[0]
    assert isinstance(handler, ErrorMailHandler)
    assert handler.use_tls is use_tls


def test_the_mailer_mails_at_most_once_per_configured_interval(restores_the_shared_logger):
    built = create_app(_config(MAIL_SERVER='smtp.example', ERRORS_TO='e@example.com', ERROR_MAIL_INTERVAL=60.0))

    assert _mail_handlers(built)[0].interval == 60.0


def test_the_mailer_reports_only_errors(restores_the_shared_logger):
    """At a lower level a busy instance would mail its operator for every warning."""
    built = create_app(_config(MAIL_SERVER='smtp.example', ERRORS_TO='e@example.com',
                               MAIL_PORT=587, MAIL_FROM='from@example.com'))

    handler = _mail_handlers(built)[0]
    assert handler.level == logging.ERROR
    assert handler.mailhost == 'smtp.example'
    assert handler.mailport == 587
    assert handler.toaddrs == ['e@example.com']


def test_several_error_recipients_become_several_addresses(
        restores_the_shared_logger):
    """SMTPHandler takes a string as one address, so an unsplit list would be a single address no server accepts, and
    nobody would know until an error had to be reported.
    """
    built = create_app(_config(MAIL_SERVER='smtp.example',
                               ERRORS_TO='a@x.example, b@x.example,'))

    assert _mail_handlers(built)[0].toaddrs == ['a@x.example', 'b@x.example']


def test_the_shared_logger_is_left_as_it_was_found(restores_the_shared_logger):
    """Shows that building an app does leave a handler on the shared logger. The next test checks that the fixture
    removed it.
    """
    from logging.handlers import SMTPHandler

    logger = logging.getLogger('app')
    before = list(logger.handlers)

    create_app(_config(MAIL_SERVER='smtp.example', ERRORS_TO='e@example.com'))

    assert any(isinstance(h, SMTPHandler) for h in logger.handlers)
    assert logger is logging.getLogger('app')
    assert len(logger.handlers) > len(before)


def test_no_mail_handler_survives_the_previous_row(restores_the_shared_logger):
    """Must stay after the test above: it checks that the fixture's teardown ran."""
    from logging.handlers import SMTPHandler

    assert [h for h in logging.getLogger('app').handlers
            if isinstance(h, SMTPHandler)] == []


def test_a_site_with_no_language_list_still_answers_a_locale(app, db_session):
    """The lookup itself fails here, unlike the case with no request. A misconfigured instance must still serve pages.
    """
    _seed()
    with app.test_request_context('/', headers={'Accept-Language': 'fr'}):
        languages = app.config.pop('LANGUAGES')
        try:
            assert get_locale() == 'en'
        finally:
            app.config['LANGUAGES'] = languages

    # The `app` fixture lives for the whole session, so a missing key would change later tests.
    assert 'LANGUAGES' in app.config


class TestAQueryStringThatIsNotUtf8:
    """Werkzeug decodes the raw query string as strict UTF-8 when request.args is first read. PieFedRequest turns that
    one failure into a 400, for every page, and leaves a UnicodeDecodeError raised by application code as the error
    it is.
    """

    # A WSGI environ holds the raw query string as bytes decoded as Latin-1 (PEP 3333): '\xd1' is byte 0xD1.
    RAW_BYTE = {'QUERY_STRING': 'q=\xd1'}

    @pytest.mark.parametrize('path', ['/', '/search', '/communities', '/instances'])
    def test_it_is_refused_with_a_400(self, app, db_session, path):
        response = app.test_client().get(path, environ_overrides=self.RAW_BYTE)

        assert response.status_code == 400

    def test_the_api_still_answers_in_its_own_shape(self, app, db_session):
        response = app.test_client().get('/api/alpha/user', environ_overrides={'QUERY_STRING': 'username=\xd1'})

        assert response.status_code == 400
        assert response.get_json()['code'] == 400

    def test_a_percent_encoded_byte_still_parses(self, app, db_session):
        with app.test_request_context('/search?q=%D1'):
            from flask import request
            assert request.args['q'] == '%D1'

    def test_a_unicode_decode_error_from_application_code_is_not_a_400(self, app, db_session):
        error = UnicodeDecodeError('utf-8', b'\xd1', 0, 1, 'invalid continuation byte')
        # The test app propagates exceptions, so the error itself reaching the client shows that it was not turned
        # into a 400.
        with patch('app.auth.routes.render_login_form', side_effect=error):
            with pytest.raises(UnicodeDecodeError) as raised:
                app.test_client().get('/auth/login')

        assert raised.value is error
