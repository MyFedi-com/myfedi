"""Property checks for URL readers, redirects and request-derived hosts.

Most functions here decide something about a URL a peer, a feed or a visitor chose: whether it may be stored, whose host
it names, whether a redirect or a fetch is safe. The checks compare that with an independent reading: whatwg_reading()
for a browser's, rfc3986_authority() for the plain authority, httpx's own for a fetch. Refusing a URL a browser would
accept fails closed and is no finding; accepting one whose host a browser or httpx reads differently is.

No database and no network: the redirect policy, instance lookups, DNS answers and nodeinfo documents are swapped for
ones the input chooses, and actor lookups find nobody. Multi-argument inputs use signatures._fields.
"""

import ipaddress
import json
import re
import socket
import unicodedata
from contextlib import contextmanager
from urllib.parse import parse_qsl, unquote_to_bytes, urlparse, urlsplit

import httpx
from flask import current_app
from furl import furl
from werkzeug.exceptions import HTTPException

import app.activitypub.routes as ap_routes
import app.storefront as storefront
import app.utils as app_utils
from app.cli import strip_tracking
from app.model_helpers import UNSAFE_URL_SCHEMES, url_scheme
from app.pinned_http import is_refused_address
from app.utils import REDIRECT_POLICY_ALL_REFERRERS, REDIRECT_POLICY_FEDERATED_SERVERS, REDIRECT_POLICY_SAME_ORIGIN, \
    REDIRECT_POLICY_TRUSTED_SERVERS, _nodeinfo2_software, _nodeinfo_href_on_host, \
    domain_from_email, guess_mime_type, has_unsafe_url_scheme, inbox_domain, is_bot, is_invalid_get_request_uri, \
    is_safe_redirect_target, is_video_hosting_site, is_video_url, mimetype_from_url, remote_instance_software, \
    requestor_domain, safe_redirect_target
from app.url_checks import MAX_URL_HOST_LENGTH, UNSAFE_SRC_SCHEMES, _host_reads_alike, domain_name_from_url, url_host, \
    url_is_parseable, url_is_storable
from tests.fuzz.targets._target import Target
from tests.fuzz.targets.ap_json import rfc3986_authority
from tests.fuzz.targets.signatures import _fields, _json_or_text, _network_forbidden, _text
from app import storefront_links

# Every caller refuses a longer URL long before these functions.
MAX_INPUT = 8 * 1024


_C0_OR_SPACE = ''.join(chr(c) for c in range(0x21))
_TAB_OR_NEWLINE = str.maketrans('', '', '\t\n\r')
_SCHEME_START = re.compile(r'([A-Za-z][A-Za-z0-9+.\-]*):')
# A browser reads a backslash in these as a slash and skips every leading slash. 'file' is special too, but its host is
# nothing a ban or an origin check is about.
SPECIAL_SCHEMES = frozenset({'http', 'https', 'ws', 'wss', 'ftp'})
# A host that holds one after percent-decoding is a URL a browser refuses outright.
_FORBIDDEN_DOMAIN = frozenset(''.join(chr(c) for c in range(0x20)) + ' #%/:<>?@[\\]^|\x7f')
# UTS46 maps these to '.'.
_FULL_STOPS = str.maketrans({'。': '.', '．': '.', '｡': '.'})

INVALID = object()  # the browser refuses the URL: nothing is navigated to or fetched


def _ipv4_number(part: str):
    """One WHATWG IPv4 part as an int, or None when it is not a number."""
    radix = 10
    if part[:2] in ('0x', '0X'):
        part, radix = part[2:], 16
    elif len(part) > 1 and part[0] == '0':
        part, radix = part[1:], 8
    if part == '':
        return 0
    digits = {10: '0123456789', 16: '0123456789abcdefABCDEF', 8: '01234567'}[radix]
    if not set(part) <= set(digits):
        return None
    return int(part, radix)


def _ends_in_a_number(host: str) -> bool:
    """The WHATWG test for a host that is to be read as an IPv4 address."""
    parts = host.split('.')
    if parts[-1] == '' and len(parts) > 1:
        parts.pop()
    last = parts[-1]
    if last and set(last) <= set('0123456789'):
        return True
    return last[:2] in ('0x', '0X') and set(last[2:]) <= set('0123456789abcdefABCDEF')


def _ipv4(host: str):
    """The WHATWG IPv4 parser: a dotted-decimal address, or INVALID. For a host that ends in a number."""
    parts = host.split('.')
    if parts[-1] == '' and len(parts) > 1:
        parts.pop()
    if len(parts) > 4 or any(part == '' for part in parts):
        return INVALID
    numbers = [_ipv4_number(part) for part in parts]
    if any(number is None for number in numbers) or any(number > 255 for number in numbers[:-1]):
        return INVALID
    if numbers[-1] >= 256 ** (5 - len(numbers)):
        return INVALID
    value = numbers[-1]
    for index, number in enumerate(numbers[:-1]):
        value += number * 256 ** (3 - index)
    return '.'.join(str((value >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def _ipv6_serialised(literal: str):
    """The WHATWG serialisation of an IPv6 literal, or INVALID.

    Written out here because str(IPv6Address) prints an IPv4-mapped address with a dotted quad and a browser does
    not.
    """
    if '%' in literal:
        return INVALID
    try:
        number = int(ipaddress.IPv6Address(literal))
    except ValueError:
        return INVALID
    pieces = [(number >> (16 * (7 - index))) & 0xFFFF for index in range(8)]
    best_start, best_length, start = -1, 1, None
    for index in range(9):
        if index < 8 and pieces[index] == 0:
            start = index if start is None else start
        elif start is not None:
            if index - start > best_length:
                best_start, best_length = start, index - start
            start = None
    if best_start < 0:
        return ':'.join(f'{piece:x}' for piece in pieces)
    head = ':'.join(f'{piece:x}' for piece in pieces[:best_start])
    tail = ':'.join(f'{piece:x}' for piece in pieces[best_start + best_length:])
    return f'{head}::{tail}'


def _domain(raw: str):
    """A special URL's host as a browser serialises it, or INVALID when the browser refuses it.

    For non-ASCII text NFKC and casefold stand in for UTS46, so the result is only an approximation.
    """
    try:
        decoded = unquote_to_bytes(raw).decode('utf-8')
    except UnicodeDecodeError:
        return INVALID
    if not decoded.isascii():
        decoded = unicodedata.normalize('NFKC', decoded.translate(_FULL_STOPS)).casefold()
    decoded = decoded.lower()
    if not decoded or set(decoded) & _FORBIDDEN_DOMAIN:
        return INVALID
    if _ends_in_a_number(decoded):
        return _ipv4(decoded)
    return decoded


def whatwg_reading(url: str):
    """(scheme, host) as a browser reads `url`, by the WHATWG URL Standard, independently of app/ and urllib.

    scheme is None for a reference without one. host is None without an authority and INVALID when the browser
    refuses the URL. Otherwise it is serialised: an IPv6 literal has no brackets, and non-ASCII text is approximated
    (see _domain).
    """
    text = url.strip(_C0_OR_SPACE).translate(_TAB_OR_NEWLINE)
    match = _SCHEME_START.match(text)
    if match is None:
        return None, None
    scheme, rest = match.group(1).lower(), text[match.end():]
    if scheme in SPECIAL_SCHEMES:
        authority = re.split(r'[/\\?#]', rest.lstrip('/\\'), maxsplit=1)[0]
    elif rest.startswith('//'):
        authority = re.split(r'[/?#]', rest[2:], maxsplit=1)[0]
    else:
        return scheme, None
    hostport = authority.rpartition('@')[2]
    if hostport.startswith('['):
        literal, closed, after = hostport[1:].partition(']')
        if not closed or (after and not after.startswith(':')):
            return scheme, INVALID
        return scheme, _ipv6_serialised(literal)
    host, _, port = hostport.partition(':')
    if port and not port.isdigit():
        return scheme, INVALID
    if scheme not in SPECIAL_SCHEMES:
        return scheme, host.lower()
    return scheme, _domain(host)


def whatwg_host(url: str):
    """whatwg_reading's host for a special scheme, else None. INVALID passes through."""
    scheme, host = whatwg_reading(url)
    return host if scheme in SPECIAL_SCHEMES else None


def _ip_text(host: str) -> str:
    """A host in the form whatwg_reading gives: an IPv6 literal in canonical form."""
    if ':' in host:
        serialised = _ipv6_serialised(host)
        return host if serialised is INVALID else serialised
    return host


_UNSAFE = frozenset({'javascript', 'vbscript', 'livescript', 'mocha', 'data'})


def check_url_predicates(data: bytes) -> None:
    """A stored link has a safe scheme, and its host is the one a browser visits.

    Otherwise a domain ban, which is checked against urlparse's host, would miss the site the link goes to.
    """
    value = _json_or_text(data[:MAX_INPUT])
    storable = url_is_storable(value)
    parseable = url_is_parseable(value)
    assert isinstance(storable, bool) and isinstance(parseable, bool)
    if not isinstance(value, str):
        assert storable is False and parseable is False, f'a {type(value).__name__} was accepted'
        return
    url = value

    scheme = url_scheme(url)
    expected_scheme, browser_host = whatwg_reading(url)
    assert scheme == (expected_scheme or ''), f'url_scheme({url!r}) = {scheme!r}, a browser reads {expected_scheme!r}'
    assert has_unsafe_url_scheme(url) is (scheme in _UNSAFE)
    assert has_unsafe_url_scheme(url, UNSAFE_SRC_SCHEMES) is (scheme in _UNSAFE - {'data'})
    assert UNSAFE_URL_SCHEMES == _UNSAFE

    try:
        urlparse(url)
        urlparse(url.lower())
        expected_parseable = True
    except ValueError:
        expected_parseable = False
    assert parseable is expected_parseable, f'url_is_parseable({url!r}) = {parseable}'

    host = url_host(url)
    assert host is None or isinstance(host, str)

    if not storable:
        return
    assert parseable, f'{url!r} is storable but not parseable'
    assert scheme not in _UNSAFE, f'{url!r} is storable with the unsafe scheme {scheme!r}'
    ban_host = urlparse(url.lower()).hostname
    assert ban_host is None or len(ban_host) <= MAX_URL_HOST_LENGTH, f'{url!r} is storable with a {len(ban_host)} host'
    assert _host_reads_alike(url)
    if scheme in SPECIAL_SCHEMES and browser_host is not INVALID:
        assert ban_host, f'{url!r} is storable with no host'
        assert browser_host == _ip_text(ban_host), (
            f'{url!r} is storable: a domain ban reads {ban_host!r}, a browser visits {browser_host!r}')
        # A ban sits on a Domain row, so every spelling of one IPv6 address must be filed under the same name.
        visited = f'[{browser_host}]' if ':' in browser_host else browser_host
        assert domain_name_from_url(url) == domain_name_from_url(f'{scheme}://{visited}/'), (
            f'{url!r} is filed under {domain_name_from_url(url)!r}, its browser host {browser_host!r} elsewhere')


def _one_spelling(host: str) -> str:
    """An instance ban's spelling of `host`: an IPv6 literal compressed and without brackets, else unchanged."""
    literal = host[1:-1] if host.startswith('[') and host.endswith(']') else host
    try:
        return ipaddress.IPv6Address(literal).compressed
    except ValueError:
        return host


def check_host_helpers(data: bytes) -> None:
    """The small host readers never raise and agree with an RFC 3986 reading of a well-formed URL."""
    from app.discovery.instance_answers import _host as answers_host
    from app.interop.workarounds import _host as workarounds_host

    text = _text(data[:MAX_INPUT])

    domain = inbox_domain(text)
    assert isinstance(domain, str), f'inbox_domain gave {domain!r}'
    assert domain == domain.lower(), f'inbox_domain({text!r}) = {domain!r} is not lower-case'
    assert not domain.endswith('.'), f'inbox_domain({text!r}) = {domain!r} kept a trailing dot'
    if text.lower().startswith(('http://', 'https://')):
        reading = rfc3986_authority(text.lower())
        if reading is not None:
            assert domain == _one_spelling(reading[0].rstrip('.')), (
                f'inbox_domain({text!r}) = {domain!r}, RFC 3986 reads {reading[0]!r}')
    elif 'http://' not in text.lower() and 'https://' not in text.lower():
        assert domain == _one_spelling(text.lower().rstrip('.')), f'inbox_domain({text!r}) = {domain!r}'

    email_domain = domain_from_email(text)
    if not text.strip() or '@' not in text:
        assert email_domain == ''
    else:
        assert email_domain == text.rpartition('@')[2], f'domain_from_email({text!r}) = {email_domain!r}'

    lowered = text.lower()
    assert is_bot(text) is ('bot' in lowered or 'meta-externalagent' in lowered)

    for reader in (answers_host, workarounds_host):
        host = reader(text)
        assert isinstance(host, str) and host == host.lower() and '@' not in host, f'{reader.__module__}._host {host!r}'
        reading = rfc3986_authority(text)
        if reading is not None and host:
            assert host == reading[0], f'{reader.__module__}._host({text!r}) = {host!r}, RFC 3986 reads {reading[0]!r}'
    assert workarounds_host(data) == ''


_VIDEO_EXTENSIONS = ('.mp4', '.webm', '.mov')
_VIDEO_SITES = ('https://youtube.com', 'https://www.youtube.com', 'https://youtu.be', 'https://www.vimeo.com',
                'https://vimeo.com', 'https://streamable.com', 'https://www.redgifs.com/watch/')


def check_media_urls(data: bytes) -> None:
    """MIME guesses are type/subtype strings, and nothing with an unsafe scheme counts as a video."""
    text = _text(data[:MAX_INPUT])

    guessed = guess_mime_type(text)
    assert isinstance(guessed, str) and '/' in guessed, f'guess_mime_type({text!r}) = {guessed!r}'

    mime = mimetype_from_url(text)
    assert mime is None or (isinstance(mime, str) and '/' in mime), f'mimetype_from_url({text!r}) = {mime!r}'
    assert mimetype_from_url('') is None and mimetype_from_url(None) is None

    video = is_video_url(text)
    assert isinstance(video, bool)
    if video:
        assert whatwg_reading(text)[0] not in _UNSAFE, f'is_video_url accepted {text!r}'
        assert urlparse(text).path.lower().endswith(_VIDEO_EXTENSIONS), f'is_video_url accepted {text!r}'

    hosting = is_video_hosting_site(text)
    assert isinstance(hosting, bool)
    if hosting:
        assert text.startswith(_VIDEO_SITES) or (
            text.lower().startswith(('http://', 'https://')) and 'videos/watch' in text), (
            f'is_video_hosting_site accepted {text!r}')


_POLICIES = (REDIRECT_POLICY_SAME_ORIGIN, REDIRECT_POLICY_TRUSTED_SERVERS, REDIRECT_POLICY_FEDERATED_SERVERS,
             REDIRECT_POLICY_ALL_REFERRERS, 'not-a-policy', None)


@contextmanager
def _redirect_policy(policy, allowed: bool):
    """The redirect policy is `policy`, and every instance lookup answers `allowed`. Yields the lookups made."""
    asked = []

    def setting(name, default=None):
        assert name == app_utils.REDIRECT_POLICY_SETTING, f'get_setting({name!r}) read by the redirect check'
        return default if policy is None else policy

    def instance_allowed(host, trusted_only):
        asked.append((host, trusted_only))
        # A real instance's domain is a plain DNS name, so the stub allows nothing else.
        return allowed and not _ends_in_a_number(host) and host.isascii() and all(
            char.isalnum() or char in '-._' for char in host)

    saved = app_utils.get_setting, app_utils.instance_redirect_allowed
    app_utils.get_setting, app_utils.instance_redirect_allowed = setting, instance_allowed
    try:
        yield asked
    finally:
        app_utils.get_setting, app_utils.instance_redirect_allowed = saved


def check_redirect_targets(data: bytes) -> None:
    """An accepted redirect stays where the policy says, by a browser's reading of the URL.

    No policy accepts a control character, a scheme other than http(s), or an authority without a scheme (//host). An
    unrecognised policy counts as same_origin.
    """
    head, rest = data[:1], data[1:MAX_INPUT]
    selector = head[0] if head else 0
    policy, allowed = _POLICIES[selector % len(_POLICIES)], bool(selector & 0x80)
    url = _json_or_text(rest)
    server = current_app.config['SERVER_NAME'].lower()

    with _redirect_policy(policy, allowed) as asked, _no_domain_rows():
        accepted = is_safe_redirect_target(url)
        assert safe_redirect_target(url, '/fallback') == (url if accepted else '/fallback')
    assert isinstance(accepted, bool)
    if not isinstance(url, str):
        assert accepted is False, f'a {type(url).__name__} was accepted'
        return
    if not accepted:
        return

    # Python's str.strip() is wider than WHATWG's, and the function under test strips first.
    candidate = url.strip().translate(_TAB_OR_NEWLINE)
    assert not any(ord(char) < 0x20 or ord(char) == 0x7F for char in candidate), f'control character in {url!r}'
    scheme, host = whatwg_reading(candidate.replace('\\', '/'))
    if scheme is None:
        assert not candidate.replace('\\', '/').startswith('//'), f'{url!r} has an authority and was accepted'
        return
    assert scheme in ('http', 'https'), f'{url!r} has the scheme {scheme!r} and was accepted'
    if host is INVALID:
        return  # a browser refuses it: no navigation happens
    assert host, f'{url!r} has no host and was accepted'
    own = host.rstrip('.') == server.partition(':')[0]  # is_local_host ignores a trailing dot
    if policy == REDIRECT_POLICY_ALL_REFERRERS:
        return
    if policy in (REDIRECT_POLICY_TRUSTED_SERVERS, REDIRECT_POLICY_FEDERATED_SERVERS) and not own:
        trusted = policy == REDIRECT_POLICY_TRUSTED_SERVERS
        assert allowed and asked and all(flag is trusted for _host, flag in asked), (
            f'{url!r} accepted under {policy} without an allowed instance')
        assert host in {_ip_text(asked_host) for asked_host, _flag in asked}, (
            f'{url!r} accepted under {policy}: instance {asked!r} asked, a browser visits {host!r}')
        return
    assert own, f'{url!r} accepted under {policy!r}: a browser visits {host!r}, not {server!r}'


# From the IANA special-purpose registries, written out because reading ipaddress's own is_global would assert nothing
# about a predicate built on it.
_NOT_PUBLIC_V4 = [ipaddress.IPv4Network(block) for block in (
    '0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8', '169.254.0.0/16', '172.16.0.0/12', '192.0.0.0/24',
    '192.0.2.0/24', '192.88.99.0/24', '192.168.0.0/16', '198.18.0.0/15', '198.51.100.0/24', '203.0.113.0/24',
    '224.0.0.0/4', '240.0.0.0/4')]
# The registry's "globally reachable" exceptions inside those blocks
_PUBLIC_V4 = [ipaddress.IPv4Network(block) for block in ('192.0.0.9/32', '192.0.0.10/32')]
# Only 2000::/3 is global unicast, and an IPv4-mapped address is as public as the IPv4 address it maps.
_GLOBAL_UNICAST = ipaddress.IPv6Network('2000::/3')
_MAPPED = ipaddress.IPv6Network('::ffff:0:0/96')
_NOT_PUBLIC_V6 = [ipaddress.IPv6Network(block) for block in (
    '2001::/23', '2001:db8::/32', '2002::/16', '3fff::/20')]
_PUBLIC_V6 = [ipaddress.IPv6Network(block) for block in (
    '2001:1::1/128', '2001:1::2/128', '2001:1::3/128', '2001:3::/32', '2001:4:112::/48', '2001:20::/28',
    '2001:30::/28')]


def is_public(address) -> bool:
    """Whether the IANA registries say `address` is globally reachable."""
    if address.version == 4:
        return (any(address in block for block in _PUBLIC_V4)
                or not any(address in block for block in _NOT_PUBLIC_V4))
    if address in _MAPPED:
        return is_public(address.ipv4_mapped)
    if any(address in block for block in _PUBLIC_V6):
        return True
    return address in _GLOBAL_UNICAST and not any(address in block for block in _NOT_PUBLIC_V6)


def _addresses(data: bytes) -> list:
    """Fuzz-chosen addresses: a tag byte (even IPv4, odd IPv6) then 4 or 16 bytes, repeated, at most 8."""
    addresses = []
    while data and len(addresses) < 8:
        size = 16 if data[0] & 1 else 4
        chunk, data = data[1:1 + size], data[1 + size:]
        if len(chunk) < size:
            break
        addresses.append(ipaddress.ip_address(chunk))
    return addresses


def _ascii_name(host: str) -> str:
    """A host name in its ASCII form, to compare two spellings of it."""
    host = host.lower().rstrip('.')
    try:
        return host.encode('idna').decode('ascii')
    except UnicodeError:
        return host


def check_invalid_get_uri(data: bytes) -> None:
    """A URL cleared for fetching goes to a public address, and the host that was checked is the one httpx fetches.

    The one documented exception is a name that does not resolve, which fails open. The second field is the
    resolver's answer: a first byte of 0xff makes it fail, and the rest is _addresses.
    """
    uri_bytes, resolver = _fields(data[:MAX_INPUT], 2)
    uri = _text(uri_bytes)
    fail_resolution = resolver[:1] == b'\xff'
    addresses = _addresses(resolver[1:])
    asked = []

    def getaddrinfo(host, port, *args, **kwargs):
        asked.append(host)
        if fail_resolution:
            raise socket.gaierror(socket.EAI_NONAME, 'fuzz: no such name')
        return [(socket.AF_INET6 if address.version == 6 else socket.AF_INET, socket.SOCK_STREAM, 6, '',
                 (str(address), 0, 0, 0) if address.version == 6 else (str(address), 0)) for address in addresses]

    for address in addresses:
        if not is_public(address):
            assert is_refused_address(address), f'is_refused_address let {address} through'

    with _network_forbidden() as attempts:
        socket.getaddrinfo = getaddrinfo
        assert current_app.debug is False
        invalid = is_invalid_get_request_uri.uncached(uri)
    assert attempts == [], f'is_invalid_get_request_uri reached the network: {attempts!r}'
    assert isinstance(invalid, bool)
    if invalid:
        return
    if fail_resolution and asked:
        return  # documented: the pinned transport refuses the connection instead
    try:
        target = httpx.URL(uri)
        fetched_host = target.host
    except (httpx.InvalidURL, ValueError, TypeError):
        return  # httpx cannot fetch it at all
    assert target.scheme in ('http', 'https'), f'{uri!r} allowed with scheme {target.scheme!r}'
    assert fetched_host and not fetched_host.lower().rstrip('.').endswith('.local'), f'{uri!r} allowed'
    try:
        literal = ipaddress.ip_address(fetched_host)
    except ValueError:
        literal = None
    if literal is not None:
        assert not asked, f'{uri!r}: the literal {fetched_host} was resolved as a name'
        assert is_public(literal), f'{uri!r} allowed: the literal {literal} is not public'
        return
    assert asked, f'{uri!r} allowed without resolving {fetched_host!r}'
    assert {_ascii_name(host) for host in asked} == {_ascii_name(fetched_host)}, (
        f'{uri!r}: {asked!r} resolved, httpx fetches {fetched_host!r}')
    for address in addresses:
        assert is_public(address), f'{uri!r} allowed: {fetched_host!r} resolves to {address}'


def _header_text(data: bytes) -> str:
    """What a WSGI header value can be: latin-1 text with no CR, LF or NUL."""
    return data.decode('latin-1').translate(str.maketrans('', '', '\r\n\x00'))


def check_requestor_domain(data: bytes) -> None:
    """The domain a User-Agent claims is the host of the URL after its last '+'."""
    user_agent = _header_text(data[:MAX_INPUT])
    with current_app.test_request_context('/.well-known/webfinger', headers={'User-Agent': user_agent}):
        domain = requestor_domain()
    assert domain is None or isinstance(domain, str), f'requestor_domain gave {domain!r}'
    if not domain:
        return
    assert '+' in user_agent
    claimed = user_agent.split('+')[-1].replace(')', '')
    # Not a hostname check: the claim is the visitor's own, and an odd host names no instance.
    assert not set(domain) & set('@/?#'), f'requestor_domain({user_agent!r}) = {domain!r}'
    reading = rfc3986_authority(claimed)
    if reading is not None and reading[0]:
        assert domain.lower() == reading[0], f'requestor_domain({user_agent!r}) = {domain!r}, RFC 3986 reads {reading[0]!r}'


_REAL_USER = ap_routes.User


class _Lookups:
    """Stands in for User, Community and Feed in app.activitypub.routes: records a query and finds nothing."""

    user_name = 'user_name'
    name = 'name'

    def __init__(self, record):
        self._record = record

    @property
    def ap_id(self):  # the columns local_named reads
        return _REAL_USER.ap_id

    @property
    def site_domain_id(self):
        return _REAL_USER.site_domain_id

    @property
    def query(self):
        return self

    def filter(self, *args, **kwargs):
        return self

    filter_by = filter

    def first(self):
        self._record.append('lookup')
        return None


@contextmanager
def _no_actor_lookups():
    """No actor exists, and each lookup is recorded in the list this yields."""
    record = []
    stub = _Lookups(record)
    saved = ap_routes.User, ap_routes.Community, ap_routes.Feed
    ap_routes.User = ap_routes.Community = ap_routes.Feed = stub
    try:
        yield record
    finally:
        ap_routes.User, ap_routes.Community, ap_routes.Feed = saved


@contextmanager
def _no_domain_rows():
    """The domain registry with no rows, which serves SERVER_NAME alone, without its database read."""
    saved = storefront.domain_rows
    storefront.domain_rows = storefront_links.domain_rows = lambda: (storefront._synthesised_primary(),)
    try:
        yield
    finally:
        storefront.domain_rows = storefront_links.domain_rows = saved


def check_webfinger_resource(data: bytes) -> None:
    """A resource on another domain is refused with a 4xx, never looked up, and nothing causes a 500.

    For acct: the domain is the text after the first '@'; for a URL it is the RFC 3986 host.
    """
    resource = _text(data[:MAX_INPUT])
    server = current_app.config['SERVER_NAME'].lower()
    with _no_actor_lookups() as lookups, _no_domain_rows(), \
            current_app.test_request_context('/.well-known/webfinger'):
        try:
            response = ap_routes.process_webfinger_request.uncached(resource, server)
        except HTTPException as refusal:
            assert 400 <= refusal.code < 500, f'{resource!r} gave {refusal.code}'
            response = None

    if resource.startswith('acct:'):
        domain = resource.split(':')[1].partition('@')[2].lower()
    elif 'https:' in resource or 'http:' in resource:
        reading = rfc3986_authority(resource)
        # None also when RFC 3986 reads no authority at all: such a malformed resource may be looked up by its last
        # path segment, which names no local actor and gets the same 404.
        domain = None if reading is None or not reading[0] else reading[0]
    else:
        assert response is None and not lookups, f'{resource!r} is neither acct: nor a URL and was answered'
        return
    if lookups:
        assert domain in (None, server), f'{resource!r} names {domain!r} and was looked up'
    if response is not None:
        assert response.status_code == 200 and not lookups
        assert domain in (None, server), f'{resource!r} names {domain!r} and was answered'
        assert response.get_json()['subject'] == f'acct:{server}@{server}'


_TRACKING = ('utm_', 'at_', 'traffic_source')


def check_strip_tracking(data: bytes) -> None:
    """No tracking parameter is left in an imported link, and a link furl cannot read comes back unchanged."""
    text = _text(data[:MAX_INPUT])
    stripped = strip_tracking(text)
    assert isinstance(stripped, str), f'strip_tracking gave {stripped!r}'
    assert strip_tracking(None) == '' and strip_tracking('') == ''
    try:
        furl(text)
    except ValueError:
        assert stripped == text, f'strip_tracking changed {text!r}, which furl cannot read'
        return
    try:
        query = urlsplit(stripped).query
    except ValueError:
        return
    for key, _value in parse_qsl(query, keep_blank_values=True):
        assert not key.startswith(_TRACKING), f'strip_tracking({text!r}) kept {key!r}'


def _fetch_host(url: str):
    """The host httpx connects to for `url`, or None when it cannot fetch it."""
    try:
        target = httpx.URL(url)
        host = target.raw_host.decode('ascii').lower().rstrip('.')
    except (httpx.InvalidURL, ValueError, TypeError):
        return None
    return host if host and target.scheme in ('http', 'https') else None


def check_nodeinfo_hrefs(data: bytes) -> None:
    """A peer's nodeinfo cannot send this server to fetch from any host but the peer's own, as httpx reads it.

    The input is the remote URL and three documents, served by a fake _nodeinfo_json.
    """
    remote_bytes, first, second, third = _fields(data[:MAX_INPUT], 4)
    remote_url = _text(remote_bytes)
    documents = {'nodeinfo': first, 'nodeinfo2': third, 'other': second}
    fetched = []
    well_known = f'{remote_url}/.well-known/nodeinfo'
    well_known2 = f'{remote_url}/.well-known/x-nodeinfo2'

    def nodeinfo_json(uri, deadline):
        fetched.append(uri)
        if _fetch_host(uri) is None:  # as httpx does, before any connection
            raise httpx.UnsupportedProtocol(f'fuzz: httpx cannot fetch {uri!r}')
        body = documents['nodeinfo' if uri == well_known else 'nodeinfo2' if uri == well_known2 else 'other']
        return json.loads(body)  # ValueError for a body that is not JSON, as the real one

    saved = app_utils._nodeinfo_json
    app_utils._nodeinfo_json = nodeinfo_json
    try:
        with _network_forbidden() as attempts:
            try:
                software = remote_instance_software(remote_url, timeout=5)
            except Exception:
                software = None
            try:
                software2 = _nodeinfo2_software(remote_url)
            except Exception:
                software2 = None
    finally:
        app_utils._nodeinfo_json = saved
    assert attempts == []

    own_host = _fetch_host(well_known)
    for uri in fetched:
        if uri in (well_known, well_known2):
            continue
        assert uri.lower().startswith('https://'), f'{uri!r} read for {remote_url!r}'
        href_host = _fetch_host(uri)
        if href_host is None:
            continue  # httpx cannot fetch it
        assert own_host and href_host == own_host, f'{uri!r} (httpx host {href_host!r}) read for {remote_url!r}'
    for name in (software, software2):
        assert name is None or (isinstance(name, str) and name and name == name.lower()), f'software {name!r}'

    for document in (_json_or_text(first), _json_or_text(second)):
        links = document.get('links') if isinstance(document, dict) else None
        for link in links if isinstance(links, list) else [document]:
            href = link.get('href') if isinstance(link, dict) else link
            if _nodeinfo_href_on_host(href, remote_url):
                assert href.lower().startswith('https://')
                assert url_host(href) and (url_host(href) or '').lower().rstrip('.') == (
                    url_host(remote_url) or '').lower().rstrip('.')
                href_host = _fetch_host(href)
                if href_host is not None and own_host is not None:  # both fetchable: one host
                    assert href_host == own_host, f'{href!r} accepted for {remote_url!r}'


_IGNORED_BY_UTS46 = ('\u00ad', '\u034f', '\u180b', '\u200b', '\u2060', '\u3164', '\ufe00', '\ufe0f', '\U000e0100')
_CSS_PREFIXES = ('', "'x' ", '"url(" ', '/* url( \' */ ', '\u0130' * 3 + ' ', "url('a') ", "url(b'c) ", 'URL( d ) ',
                 "xurl(a')' ) ", '\\"x ', 'u\\72l(z) ', "1url(a')' ) ", '@url(a) ')
_CSS_URL_SPELLINGS = ('url(', 'u\\72l(', '\\75 rl(', '\\url(', 'UR\\4c(')


def check_browser_host(data: bytes) -> None:
    """storefront_links.browser_host reads the host a browser loads a URL from, and the CSS and srcset scanners find it.

    whatwg_reading is exact for ASCII hosts only, so other hosts are covered by respelling an ASCII one with
    characters UTS-46 deletes or maps back. For a URL the browser refuses, a host may still be named: hiding too much
    is safe.
    """
    url = _text(data[:MAX_INPUT])
    for candidate in (url, 'https:' + url, '//' + url):
        host = storefront_links.browser_host(candidate)
        assert isinstance(host, str), f'browser_host({candidate!r}) = {host!r}'
        scheme, expected = whatwg_reading(candidate if not candidate.startswith('//') else 'https:' + candidate)
        if scheme not in SPECIAL_SCHEMES or expected is INVALID or expected is None:
            continue
        if host == storefront_links.UNMAPPABLE or not unquote_to_bytes(candidate.encode('utf-8', 'surrogatepass')).isascii():
            continue
        if ':' in expected:
            address = ipaddress.ip_address(expected)
            address = getattr(address, 'ipv4_mapped', None) or address
            assert host and ipaddress.ip_address(host) == address, (
                f'browser_host({candidate!r}) = {host!r}, a browser reads [{expected}]')
        else:
            assert host == expected.rstrip('.'), f'browser_host({candidate!r}) = {host!r}, a browser reads {expected!r}'

    host = storefront_links.browser_host('https:' + url)
    if host.isascii() and host.isprintable() and host and ':' not in host and host != storefront_links.UNMAPPABLE \
            and not storefront_links._ends_in_a_number(host):  # dropping a trailing dot ('0..') made it a domain
        cut = len(data) % len(host)
        spellings = [f'https://{host[:cut]}{ignored}{host[cut:]}/x' for ignored in _IGNORED_BY_UTS46]
        spellings.append('https://' + ''.join(chr(ord(c) + 0xfee0) if '!' <= c <= '~' else c for c in host) + '/x')
        for spelling in spellings:
            assert storefront_links.browser_host(spelling) == host, f'{spelling!r} is not read as {host!r}'

    for token in storefront_links._css_urls(url):
        assert isinstance(token, str)
        assert isinstance(storefront_links.browser_host(token), str)  # a token may hold any code point an escape names
    for s3_host in ('cdn.example.test', '203.0.113.5'):
        assert isinstance(storefront_links._names_host(url, s3_host), bool)
    for start, end in storefront_links._srcset_urls(url):
        assert 0 <= start < end <= len(url) and url[start] not in '\t\n\f\r ,'
    bare = ''.join(c for c in url if not c.isspace() and c not in ')\'"\\/*(')
    if bare:
        for prefix in _CSS_PREFIXES:
            for spelling in _CSS_URL_SPELLINGS:
                assert bare in storefront_links._css_urls(f'{prefix}{spelling}{bare})'), f'{prefix!r} hides {spelling}{bare!r})'


_SISTER = 'shop.example'
_LOCAL_ONLY = 'abc.onion'


@contextmanager
def _a_sister_domain():
    """domain_rows gives the primary domain, a federating sister and a local-only one, without its database read."""
    default = storefront._synthesised_primary()
    sister = default._replace(domain=_SISTER, is_primary=False, is_onion=False, id=2, instance_id=2)
    local_only = default._replace(domain=_LOCAL_ONLY, scheme='http', federates=False, is_primary=False, is_onion=True,
                                  id=3, instance_id=3)
    saved = storefront.domain_rows
    storefront.domain_rows = lambda: (default, sister, local_only)
    try:
        yield default, sister, local_only
    finally:
        storefront.domain_rows = saved


_DEFAULT_PORT = {'http': 80, 'https': 443}


def check_domain_of_url(data: bytes) -> None:
    """A lookalike is never one of ours: the host, the scheme and the port must all match, with no userinfo."""
    url = _text(data[:MAX_INPUT])
    with _a_sister_domain() as hosted:
        for candidate in (url, f'https://{url}', f'https://{_SISTER}{url}', f'//{_SISTER}{url}',
                          f'http://{_LOCAL_ONLY}{url}'):
            found = storefront.domain_of_url(candidate)
            federating = storefront.federating_domain_of_url(candidate)
            assert federating == (found if found is not None and found.federates else None), candidate
            if found is None:
                continue
            assert found in hosted, f'{candidate!r} gave {found!r}'
            scheme, host = whatwg_reading(candidate)
            assert scheme in _DEFAULT_PORT and host is not INVALID and host.rstrip('.') == found.domain, (
                f'{candidate!r} is {found.domain}, a browser reads {scheme!r} {host!r}')
            parts = urlsplit(candidate)
            assert '@' not in parts.netloc, candidate
            authority_port = urlsplit(f'//{storefront.domain_authority(found)}').port
            assert parts.port in ({authority_port} if authority_port else {None, _DEFAULT_PORT[scheme]}), candidate


# No regex here has a backtracking shape, but browser_host's scanners are timed.
TARGETS = [
    Target(name='url_predicates', check=check_url_predicates, surface='urls', budget_ms=None, needs_app=False),
    Target(name='url_host_helpers', check=check_host_helpers, surface='urls', budget_ms=None, needs_app=False),
    Target(name='media_urls', check=check_media_urls, surface='urls', budget_ms=None, needs_app=False),
    Target(name='redirect_targets', check=check_redirect_targets, surface='urls', budget_ms=None, needs_app=True),
    Target(name='invalid_get_uri', check=check_invalid_get_uri, surface='urls', budget_ms=None, needs_app=True),
    Target(name='requestor_domain', check=check_requestor_domain, surface='urls', budget_ms=None, needs_app=True),
    Target(name='webfinger_resource', check=check_webfinger_resource, surface='urls', budget_ms=None,
           needs_app=True),
    Target(name='strip_tracking', check=check_strip_tracking, surface='urls', budget_ms=None, needs_app=False),
    Target(name='storefront_browser_host', check=check_browser_host, surface='urls', budget_ms=200, needs_app=False),
    Target(name='nodeinfo_hrefs', check=check_nodeinfo_hrefs, surface='urls', budget_ms=None, needs_app=False),
    Target(name='federation_domain_of_url', check=check_domain_of_url, surface='urls', budget_ms=None,
           needs_app=True),
]
