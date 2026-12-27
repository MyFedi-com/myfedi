"""The trusted client-IP source: `app.get_ip_address`, Flask-Limiter's key function, and `app.utils.ip_address`, behind
IP bans, geolocation and the `user.ip_address` column. The client must not be able to choose the address either gives.

The default is `request.remote_addr`, which `ProxyFix(x_for=1)` takes from the last entry of `X-Forwarded-For`, the one
the trusted reverse proxy appended. `TRUSTED_CLIENT_IP_HEADER` names a header to read instead, for a CDN with its own
(Cloudflare: `CF-Connecting-IP`). The `app` fixture lasts the whole session, so tests that change config put it back.
"""

import pytest

from app import get_ip_address
from app.utils import ip_address

HEADER_SETTING = 'TRUSTED_CLIENT_IP_HEADER'

# every behavioural test runs against both names, which must stay one implementation
BOTH = pytest.mark.parametrize('resolve', [get_ip_address, ip_address],
                               ids=['limiter_key_function', 'app.utils.ip_address'])


@pytest.fixture
def trusted_header(app):
    """Set TRUSTED_CLIENT_IP_HEADER for one test."""
    original = app.config.get(HEADER_SETTING)

    def configure(value):
        app.config[HEADER_SETTING] = value

    yield configure
    app.config[HEADER_SETTING] = original


class TestDefaultIsRemoteAddr:
    """Headers a client can write are ignored. Otherwise anyone could pick their own rate-limit bucket or step around
    an IP ban by sending one.
    """

    @BOTH
    def test_remote_addr_is_used_when_no_header_is_configured(self, app, resolve):
        with app.test_request_context(environ_base={'REMOTE_ADDR': '9.9.9.9'}):
            assert resolve() == '9.9.9.9'

    @BOTH
    def test_a_spoofed_forwarded_for_does_not_change_the_answer(self, app, resolve):
        with app.test_request_context(headers={'X-Forwarded-For': '1.2.3.4'},
                                      environ_base={'REMOTE_ADDR': '9.9.9.9'}):
            assert resolve() == '9.9.9.9'

    @BOTH
    def test_a_spoofed_cloudflare_header_does_not_change_the_answer(self, app, resolve):
        with app.test_request_context(headers={'CF-Connecting-IP': '1.2.3.4'},
                                      environ_base={'REMOTE_ADDR': '9.9.9.9'}):
            assert resolve() == '9.9.9.9'

    @BOTH
    def test_a_header_the_deployment_did_not_configure_is_ignored(self, app, resolve, trusted_header):
        """Configuring one header does not make every header trusted."""
        trusted_header('CF-Connecting-IP')
        with app.test_request_context(headers={'X-Forwarded-For': '1.2.3.4',
                                               'True-Client-IP': '2.3.4.5'},
                                      environ_base={'REMOTE_ADDR': '9.9.9.9'}):
            assert resolve() == '9.9.9.9'


class TestConfiguredHeader:
    """The header the deployment names."""
    @BOTH
    def test_the_configured_header_is_used(self, app, resolve, trusted_header):
        trusted_header('CF-Connecting-IP')
        with app.test_request_context(headers={'CF-Connecting-IP': '1.2.3.4'},
                                      environ_base={'REMOTE_ADDR': '9.9.9.9'}):
            assert resolve() == '1.2.3.4'

    @BOTH
    def test_an_absent_configured_header_falls_back_to_remote_addr(self, app, resolve, trusted_header):
        trusted_header('CF-Connecting-IP')
        with app.test_request_context(environ_base={'REMOTE_ADDR': '9.9.9.9'}):
            assert resolve() == '9.9.9.9'

    @BOTH
    def test_an_empty_configured_header_falls_back_to_remote_addr(self, app, resolve, trusted_header):
        trusted_header('CF-Connecting-IP')
        with app.test_request_context(headers={'CF-Connecting-IP': ''},
                                      environ_base={'REMOTE_ADDR': '9.9.9.9'}):
            assert resolve() == '9.9.9.9'

    @BOTH
    def test_a_comma_separated_header_yields_the_last_entry(self, app, resolve, trusted_header):
        """Each hop appends the address it saw, so only the last entry, written by the nearest proxy, cannot be forged
        by the client.
        """
        trusted_header('X-Forwarded-For')
        with app.test_request_context(headers={'X-Forwarded-For': '1.2.3.4, 5.6.7.8, 9.9.9.9'},
                                      environ_base={'REMOTE_ADDR': '10.0.0.1'}):
            assert resolve() == '9.9.9.9'

    @BOTH
    def test_surrounding_whitespace_is_stripped(self, app, resolve, trusted_header):
        trusted_header('CF-Connecting-IP')
        with app.test_request_context(headers={'CF-Connecting-IP': '  1.2.3.4  '},
                                      environ_base={'REMOTE_ADDR': '9.9.9.9'}):
            assert resolve() == '1.2.3.4'

    @BOTH
    def test_a_header_name_is_matched_case_insensitively(self, app, resolve, trusted_header):
        """An operator who writes `cf-connecting-ip` must not silently get the default."""
        trusted_header('cf-connecting-ip')
        with app.test_request_context(headers={'CF-Connecting-IP': '1.2.3.4'},
                                      environ_base={'REMOTE_ADDR': '9.9.9.9'}):
            assert resolve() == '1.2.3.4'


class TestNoAddressAtAll:
    """Callers use the answer in Redis keys and columns, so it is an empty string and never None."""
    @BOTH
    def test_a_request_without_a_remote_addr_yields_the_empty_string(self, app, resolve):
        with app.test_request_context(environ_base={'REMOTE_ADDR': None}):
            assert resolve() == ''

    def test_outside_a_request_context_yields_the_empty_string(self, app):
        with app.app_context():
            assert ip_address() == ''


class TestTheTwoFunctionsAgree:
    """Rate limiting and IP bans have to see one client the same way."""

    def test_they_are_the_same_implementation(self):
        assert ip_address is get_ip_address

    @pytest.mark.parametrize('configured,headers,remote_addr', [
        (None, {}, '9.9.9.9'),
        (None, {'X-Forwarded-For': '1.2.3.4'}, '9.9.9.9'),
        (None, {'CF-Connecting-IP': '1.2.3.4'}, '9.9.9.9'),
        ('CF-Connecting-IP', {'CF-Connecting-IP': '1.2.3.4'}, '9.9.9.9'),
        ('CF-Connecting-IP', {}, '9.9.9.9'),
        ('X-Forwarded-For', {'X-Forwarded-For': '1.2.3.4, 9.9.9.9'}, '10.0.0.1'),
    ])
    def test_same_request_same_answer(self, app, trusted_header, configured, headers, remote_addr):
        if configured is not None:
            trusted_header(configured)
        with app.test_request_context(headers=headers,
                                      environ_base={'REMOTE_ADDR': remote_addr}):
            assert get_ip_address() == ip_address()


class TestThroughTheRealWsgiStack:
    """End to end through ProxyFix, which `app.test_request_context` bypasses, so the tests above cannot show that it
    and the default fit together.
    """

    def test_the_proxys_appended_entry_wins_over_the_clients(self, app, site):
        original_debug = app.config['DEBUG']
        try:
            app.config['DEBUG'] = True  # /test_ip is @debug_mode_only
            with app.test_client() as client:
                response = client.get('/test_ip',
                                      headers={'X-Forwarded-For': '1.2.3.4, 203.0.113.7'},
                                      environ_base={'REMOTE_ADDR': '10.0.0.1'})
            assert response.status_code == 200
            assert response.text.split(' ')[0] == '203.0.113.7'
        finally:
            app.config['DEBUG'] = original_debug
