"""`app.utils.is_safe_redirect_target`, the check on redirect targets that a user can influence.

Everything here runs under the default redirect policy, same origin only. The other policies, and that none of them
relaxes the parsing pinned here, are in tests/test_redirect_policy.py. The function reads a setting, so these tests need
the database. SERVER_NAME under test is 'test.piefed.local'.
"""

import pytest

from app.utils import is_safe_redirect_target

pytestmark = pytest.mark.usefixtures('site')


class TestRelativeUrlsAreSameOriginByDefinition:
    """No host in the URL: it can only lead to this site."""

    @pytest.mark.parametrize('url', [
        '/foo',
        'foo',
        '/foo/bar?x=1#frag',
        'foo?x=1',
        '/',
        '?x=1',
        '#frag',
    ])
    def test_a_relative_url_is_accepted(self, app, url):
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is True


class TestSameOriginAbsoluteUrls:
    """Our own host, whatever its case, scheme or port."""

    @pytest.mark.parametrize('url', [
        'https://test.piefed.local/x',
        'http://test.piefed.local/x',
        'https://test.piefed.local',
        'https://TEST.PieFed.Local/x',          # hosts are case-insensitive
        'https://test.piefed.local:5000/x',     # port is not part of the check
    ])
    def test_our_own_host_is_accepted(self, app, url):
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is True


class TestCrossOriginIsRejected:
    """Other hosts, and the shapes that make one look like ours."""

    def test_another_host_is_rejected(self, app):
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://evil.example/x') is False

    def test_the_substring_lookalike_is_rejected(self, app):
        """The server name appears in the query string, so a substring test would take this for our site."""
        with app.test_request_context('/'):
            assert is_safe_redirect_target(
                'https://evil.example/?x=test.piefed.local') is False

    @pytest.mark.parametrize('url', [
        'https://evil.example/#test.piefed.local',
        'https://evil.example/test.piefed.local',
        'https://test.piefed.local.evil.example/x',
        'https://eviltest.piefed.local/x',
    ])
    def test_other_shapes_that_merely_contain_the_server_name_are_rejected(self, app, url):
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False

    def test_userinfo_cannot_smuggle_our_host_in(self, app):
        """Everything before the `@` is userinfo, which browsers ignore for navigation: the host is evil.example."""
        with app.test_request_context('/'):
            assert is_safe_redirect_target(
                'https://test.piefed.local@evil.example/') is False

    @pytest.mark.parametrize('url', [
        '//evil.example/x',
        '//evil.example',
        '//test.piefed.local@evil.example/x',
    ])
    def test_protocol_relative_urls_are_rejected(self, app, url):
        """No scheme, so it looks relative to a naive check, but a browser reads it as another origin."""
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False

    @pytest.mark.parametrize('url', [
        '/\\evil.example/x',
        '\\\\evil.example/x',
        '/\\\\evil.example',
    ])
    def test_backslash_authority_bypasses_are_rejected(self, app, url):
        """WHATWG URL treats a backslash in the authority position as a slash, so `/\\evil.example` navigates to another
        origin even though urlparse reports it as a relative path."""
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False


class TestNonHttpSchemesAreRejected:
    """Schemes a browser would run or open instead of navigating to our site."""

    @pytest.mark.parametrize('url', [
        'javascript:alert(1)',
        'data:text/html,<script>alert(1)</script>',
        'file:///etc/passwd',
        'ftp://test.piefed.local/x',
        'JavaScript:alert(1)',
        'jAvAsCrIpT:alert(1)',
    ])
    def test_only_http_and_https_are_accepted(self, app, url):
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False


class TestMalformedAndUnparseable:
    """What cannot be parsed, or parses differently in a browser, is refused without raising."""

    def test_a_malformed_ipv6_host_is_rejected_and_does_not_raise(self, app):
        """urlparse raises ValueError('Invalid IPv6 URL') here."""
        with app.test_request_context('/'):
            assert is_safe_redirect_target('http://[::1') is False

    @pytest.mark.parametrize('url', [
        'https://[::1]:notaport/x',
        'http://test.piefed.local:99999999/x',
        'https://[fe80::1%25eth0/x',
    ])
    def test_anything_that_will_not_parse_is_rejected(self, app, url):
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False

    @pytest.mark.parametrize('url', ['', '   ', None, 'https://', '//'])
    def test_nothing_to_redirect_to_is_rejected(self, app, url):
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False

    @pytest.mark.parametrize('url', [
        'https://evil.exam\tple/x',
        'https://evil.exam\nple/x',
        'ht\ttps://evil.example/x',
        '/foo\x00bar',
    ])
    def test_control_characters_are_rejected(self, app, url):
        """Browsers strip tab, CR and LF from a URL before parsing it, so parsing the raw string can disagree with the
        browser about the host."""
        with app.test_request_context('/'):
            assert is_safe_redirect_target(url) is False

    def test_a_non_string_is_rejected(self, app):
        with app.test_request_context('/'):
            assert is_safe_redirect_target(object()) is False


class TestServerNameWithAPort:
    """env.sample ships SERVER_NAME=127.0.0.1:5000. The port is dropped before hosts are compared; otherwise every
    absolute URL would be rejected on such a deployment."""

    @pytest.fixture
    def server_name(self, app):
        original = app.config['SERVER_NAME']
        app.config['SERVER_NAME'] = '127.0.0.1:5000'
        yield
        app.config['SERVER_NAME'] = original

    def test_our_host_is_accepted_when_server_name_carries_a_port(self, app, server_name):
        with app.test_request_context('/'):
            assert is_safe_redirect_target('http://127.0.0.1:5000/x') is True

    def test_the_same_host_on_another_port_is_accepted(self, app, server_name):
        with app.test_request_context('/'):
            assert is_safe_redirect_target('http://127.0.0.1/x') is True

    def test_another_host_is_still_rejected(self, app, server_name):
        with app.test_request_context('/'):
            assert is_safe_redirect_target('http://evil.example:5000/x') is False


class TestNoServerNameConfigured:
    """With an empty SERVER_NAME only relative URLs can be ours."""

    @pytest.fixture
    def blank_server_name(self, app):
        original = app.config['SERVER_NAME']
        app.config['SERVER_NAME'] = ''
        yield
        app.config['SERVER_NAME'] = original

    def test_relative_urls_still_work(self, app, blank_server_name):
        with app.test_request_context('/'):
            assert is_safe_redirect_target('/foo') is True

    def test_no_absolute_url_can_be_matched(self, app, blank_server_name):
        with app.test_request_context('/'):
            assert is_safe_redirect_target('https://test.piefed.local/x') is False
