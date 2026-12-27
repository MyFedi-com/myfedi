"""`is_invalid_get_request_uri` in app/utils.py, the guard against server-side request forgery. `get_request` and other
fetches ask it about a URL, such as one from a peer's document or a search box, before this server requests it.

An answer here is not the last word: the request resolves the name again, so app/pinned_http.py applies the same address
test to the connection itself, against DNS rebinding.
"""
import pytest
from flask import current_app

from app.utils import is_invalid_get_request_uri


@pytest.fixture(autouse=True)
def not_debugging(app, monkeypatch):
    """The guard allows everything under DEBUG, so it must be off here."""
    monkeypatch.setitem(current_app.config, 'DEBUG', False)


@pytest.fixture
def resolves(monkeypatch):
    """Make `getaddrinfo` answer with chosen addresses, so that no test needs real DNS."""
    def install(*addresses):
        def getaddrinfo(host, port, *arguments, **keywords):
            import socket as socket_module

            return [(socket_module.AF_INET, socket_module.SOCK_STREAM, 6, '',
                     (address, 0)) for address in addresses]

        monkeypatch.setattr('app.utils.socket.getaddrinfo', getaddrinfo)
    return install


class TestEveryIpv6LiteralUsedToBeAllowed:
    """An IPv6 literal keeps its brackets in furl's host. Unless they are removed it parses as no address and fails to
    resolve, and a failed resolution is allowed.
    """

    @pytest.mark.parametrize('host', [
        '[::1]',
        '[fd00::1]',
        '[fe80::1]',
        '[::ffff:127.0.0.1]',
        '[::ffff:10.0.0.1]',
        '[::ffff:169.254.169.254]',
        '[::]',
    ])
    def test_a_bracketed_literal_is_read_as_an_address(self, app, host):
        assert is_invalid_get_request_uri(f'https://{host}/actor') is True

    def test_a_bracketed_literal_with_a_port(self, app):
        """A port is what reaches a database or an internal service."""
        assert is_invalid_get_request_uri('https://[::1]:5432/actor') is True

    def test_a_public_bracketed_literal_still_works(self, app):
        assert is_invalid_get_request_uri(
            'https://[2606:4700:4700::1111]/actor') is False


class TestAddressesThatUsedToGetThrough:
    """Addresses that `ipaddress` calls global but that are not on the public internet: IPv4-compatible and NAT64 forms
    holding a private address, and multicast.
    """

    @pytest.mark.parametrize('host', [
        '[::7f00:1]',
        '[::ffff:0:127.0.0.1]',
        '[64:ff9b::7f00:1]',
        '[64:ff9b::a00:1]',
        '[ff02::1]',
        '224.0.0.1',
        # fec0::/10 is the old site-local block. `ipaddress` calls it global, but a site may still route it to its own
        # hosts.
        '[fec0::1]',
        '[fef9:1468:7474:601:6814:7473:b874:0]',
    ])
    def test_it_is_refused(self, app, host):
        assert is_invalid_get_request_uri(f'https://{host}/actor') is True


class TestAddressesThatWereAlreadyRefused:
    """Literal addresses that are not public."""

    @pytest.mark.parametrize('host', [
        '127.0.0.1',
        '10.0.0.1',
        '192.168.1.1',
        '172.16.0.1',
        '169.254.169.254',  # the cloud metadata service
        '0.0.0.0',
        '[::1]',
        '[fd00::1]',
        '[fe80::1]',
        '[::ffff:127.0.0.1]',
        '[::ffff:169.254.169.254]',
        '100.64.0.1',
    ])
    def test_it_is_still_refused(self, app, host):
        assert is_invalid_get_request_uri(f'https://{host}/actor') is True


class TestAddressesThatMustStillWork:
    """The guard must not cut off ordinary peers."""

    @pytest.mark.parametrize('host', [
        '8.8.8.8',
        '1.1.1.1',
        '93.184.216.34',
        '[2606:4700:4700::1111]',
        '[2001:4860:4860::8888]',
        '[2a00:1450:4001:827::200e]',
    ])
    def test_it_is_allowed(self, app, host):
        assert is_invalid_get_request_uri(f'https://{host}/actor') is False


class TestWhatTheUriItselfDecides:
    """What is refused from the URI alone, before any lookup."""

    def test_a_uri_with_no_host(self, app):
        assert is_invalid_get_request_uri('/relative/path') is True

    def test_a_uri_with_a_scheme_but_no_host(self, app):
        """The relative path above is stopped by its scheme. Only the check for a missing host refuses these."""
        assert is_invalid_get_request_uri('http:///path') is True
        assert is_invalid_get_request_uri('https:///path') is True

    def test_an_empty_uri(self, app):
        assert is_invalid_get_request_uri('') is True

    @pytest.mark.parametrize('uri', [
        'ftp://example.com/x',
        'file:///etc/passwd',
        'gopher://example.com/x',
        'data:text/plain,hello',
    ])
    def test_a_scheme_that_is_not_http(self, app, uri):
        assert is_invalid_get_request_uri(uri) is True

    def test_a_mdns_host(self, app):
        """mDNS names are refused by name, since what they resolve to depends on the network."""
        assert is_invalid_get_request_uri('https://printer.local/actor') is True

    def test_a_mdns_host_with_a_port(self, app):
        assert is_invalid_get_request_uri('https://printer.local:8443/x') is True

    def test_something_that_is_not_a_uri_at_all(self, app):
        """What cannot be parsed cannot be vouched for."""
        assert is_invalid_get_request_uri('http://[') is True

    @pytest.mark.parametrize('uri', [None, 5, [], {}])
    def test_something_that_is_not_a_string(self, app, uri):
        assert is_invalid_get_request_uri(uri) is True


class TestWhenAHostnameHasToBeResolved:
    """Every address a name resolves to must be public."""

    def test_a_name_that_resolves_to_a_public_address(self, app, resolves):
        resolves('93.184.216.34')

        assert is_invalid_get_request_uri('https://peer.example/actor') is False

    def test_a_name_that_resolves_to_loopback(self, app, resolves):
        resolves('127.0.0.1')

        assert is_invalid_get_request_uri('https://peer.example/actor') is True

    def test_a_name_that_resolves_to_the_metadata_service(self, app, resolves):
        resolves('169.254.169.254')

        assert is_invalid_get_request_uri('https://peer.example/actor') is True

    def test_a_name_that_resolves_to_the_nat64_prefix(self, app, resolves):
        """An attacker reaches the prefix through a name they control."""
        resolves('64:ff9b::7f00:1')

        assert is_invalid_get_request_uri('https://peer.example/actor') is True

    def test_one_bad_address_among_good_ones_is_enough(self, app, resolves):
        """Otherwise a record that also lists one public address would be a way through."""
        resolves('93.184.216.34', '127.0.0.1')

        assert is_invalid_get_request_uri('https://peer.example/actor') is True

    def test_all_good_addresses_are_allowed(self, app, resolves):
        resolves('93.184.216.34', '8.8.8.8')

        assert is_invalid_get_request_uri('https://peer.example/actor') is False

    @pytest.mark.parametrize('uri', ['https://a b.example/actor', 'https://a|b.example/', 'https://a{b}.example/'])
    def test_a_name_holding_a_character_no_hostname_holds_is_refused(self, app, resolves, uri):
        """furl keeps such a character and httpx percent-encodes it, so the name judged here would not be the name
        fetched.
        """
        resolves('93.184.216.34')

        assert is_invalid_get_request_uri(uri) is True

    def test_an_underscore_or_an_internationalised_name_still_resolves(self, app, resolves):
        resolves('93.184.216.34')

        assert is_invalid_get_request_uri('https://my_host.example/actor') is False
        assert is_invalid_get_request_uri('https://bücher.example/actor') is False

    def test_a_resolution_failure_fails_open(self, app, monkeypatch):
        """Deliberate: a flaky nameserver must not make a valid peer unreachable. This is the one place where the guard
        chooses availability.
        """
        import socket as socket_module

        def failing(*arguments, **keywords):
            raise socket_module.gaierror('temporary failure')

        monkeypatch.setattr('app.utils.socket.getaddrinfo', failing)

        assert is_invalid_get_request_uri('https://peer.example/actor') is False

    def test_a_resolution_timeout_fails_open_too(self, app, monkeypatch):
        import socket as socket_module

        def timing_out(*arguments, **keywords):
            raise socket_module.timeout('timed out')

        monkeypatch.setattr('app.utils.socket.getaddrinfo', timing_out)

        assert is_invalid_get_request_uri('https://peer.example/actor') is False

    def test_a_resolution_error_that_is_not_dns_is_refused(self, app, monkeypatch):
        """Only a DNS failure or a timeout is allowed through."""
        def exploding(*arguments, **keywords):
            raise RuntimeError('something else')

        monkeypatch.setattr('app.utils.socket.getaddrinfo', exploding)

        assert is_invalid_get_request_uri('https://peer.example/actor') is True


class TestDebugTurnsTheGuardOff:
    """A development server may fetch from itself."""

    def test_nothing_is_refused_under_debug(self, app, monkeypatch):
        """This lets a developer federate with localhost. It also shows that the `not_debugging` fixture is needed."""
        monkeypatch.setitem(current_app.config, 'DEBUG', True)

        assert is_invalid_get_request_uri('https://127.0.0.1/actor') is False
        assert is_invalid_get_request_uri('file:///etc/passwd') is False
