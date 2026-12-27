"""What discovery refuses to store or show: banned or non-allowlisted instances, banned domains, PeerTube isolation-list
hosts; and how third-party names and urls are cleaned."""
import re
from urllib.parse import urlparse, urlsplit

import httpx
import idna

from flask import current_app

from app.extensions import cache, db
from app.models import Domain
from app.storefront import is_local_host
from app.utils import get_setting, instance_allowed, instance_banned, retrieve_peertube_block_list
from app.url_checks import canonical_host, url_is_storable

NAME_LIMIT = 256
URL_LIMIT = 1024

_TAG = re.compile(r'<[^>]*>')
_CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f]+')
_SPACE = re.compile(r'\s+')
_NSFW = re.compile(r'\bnsfw\b|\b18\+|\bporn', re.IGNORECASE)


class _IsolationListUnreadable(Exception):
    """Raised inside the memoized read, so that a failed fetch is not cached for a day."""


@cache.memoize(timeout=86400)
def _isolation_list() -> frozenset:
    """The list's hosts, cached for a day. Raises instead of returning an empty list, which would be cached too."""
    listing = retrieve_peertube_block_list()
    if not listing:   # the real list is never empty
        raise _IsolationListUnreadable
    return frozenset(line.strip().lower() for line in listing.split('\n') if line.strip())


def peertube_isolated_hosts() -> frozenset:
    """Hosts on the PeerTube isolation list (https://peertube_isolation.frama.io/), kept for a day once read.
    Empty when the list cannot be fetched, and that is not cached, so the next refresh tries again:
    `flask init-db` already copied the list into banned_instances, which is checked anyway."""
    try:
        return _isolation_list()
    except _IsolationListUnreadable:
        current_app.logger.info('discovery: PeerTube isolation list unreachable, treated as empty')
    except Exception:  # the helper guards only its HTTP call, not malformed JSON
        current_app.logger.exception('discovery: PeerTube isolation list unreadable, treated as empty')
    return frozenset()


def banned_domain_names() -> frozenset:
    """Every banned Domain's name, read once so that a refresh can test each entry's host in memory."""
    return frozenset(name for (name,) in db.session.query(Domain.name).filter(Domain.banned == True))


def host_is_excluded(host: str, isolated: frozenset, banned_domains: frozenset | None = None) -> bool:
    """True for an empty, isolated, banned or non-allowlisted host, a banned Domain, or one of our own domains, which
    discovery never fetches or follows. `banned_domains`, when given, is banned_domain_names() read up front; without it
    the Domain table is asked for this host alone. An IPv6 literal is compared in canonical_host's spelling, the one
    Domain names hold it in."""
    if not host or is_local_host(host):
        return True
    host = canonical_host(host.strip().lower().rstrip('.'))
    if host in isolated or instance_banned(host):
        return True
    if get_setting('use_allowlist', False) and not instance_allowed(host):
        return True
    if banned_domains is not None:
        return host in banned_domains
    return db.session.query(Domain.id).filter(Domain.name == host, Domain.banned == True).first() is not None


def ascii_host(url) -> str | None:
    """The host of `url` in lower-case IDNA ASCII form, trailing dot stripped, as httpx reads it. None when httpx cannot
    parse it or it has no host. Only a comparison helper: request_host is the gate for a fetch."""
    try:
        host = httpx.URL(url).raw_host.decode('ascii')
    except (httpx.InvalidURL, TypeError, ValueError):
        return None
    return host.rstrip('.').lower() or None


def strict_ascii_host(host: str) -> str | None:
    """`host` as the stdlib parsed it, in lower-case IDNA ASCII form with NO mapping: an ASCII host is only
    lower-cased; a non-ASCII one is split on '.' alone and each label strictly IDNA 2008 encoded, so an ideographic
    full stop or a fullwidth letter -- which httpx's UTS46 mapping would fold into another host -- is refused (None)."""
    host = host.rstrip('.')
    if host.isascii():
        return host.lower()
    try:
        return b'.'.join(idna.alabel(label) for label in host.split('.')).decode('ascii').lower()
    except (idna.IDNAError, UnicodeError):
        return None


def request_host(url) -> str | None:
    """The host an httpx request for `url` would connect to (IDNA, lower-cased, trailing dot stripped), judged by
    httpx's own parser so a gate and the request cannot disagree. None -- refuse the URL -- when it carries
    userinfo or a backslash, when httpx or the stdlib cannot parse it, or when the two parsers name different
    hosts."""
    if not isinstance(url, str) or '\\' in url:
        return None
    try:
        target = httpx.URL(url)
        stdlib_host = urlsplit(url).hostname
        host = target.raw_host.decode('ascii')
    except (httpx.InvalidURL, ValueError):
        return None
    if target.userinfo or not host or stdlib_host is None:
        return None
    host = host.rstrip('.').lower()
    if not host or strict_ascii_host(stdlib_host) != host:
        return None
    return host


def url_is_excluded(url) -> bool:
    """True when a fetch of `url` must not be made: the URL is refused by request_host, or its host (in IDNA or
    Unicode form) is a banned or non-allowlisted instance or a banned Domain. The PeerTube isolation list is in
    banned instances already (init-db copies it), so it is not fetched here."""
    host = request_host(url)
    if host is None:
        return True
    unicode_host = httpx.URL(url).host.rstrip('.').lower()
    return host_is_excluded(host, frozenset()) or (unicode_host != host and host_is_excluded(unicode_host, frozenset()))


def clean_name(value, limit: int = NAME_LIMIT) -> str | None:
    """Plain text: tags and control characters removed, whitespace collapsed, capped. None if empty."""
    if not isinstance(value, str):
        return None
    text = _SPACE.sub(' ', _CONTROL.sub(' ', _TAG.sub('', value))).strip()
    return text[:limit].strip() or None


def clean_https_url(value, limit: int = URL_LIMIT) -> str | None:
    """The URL unchanged when it is a storable https one with a host, at most `limit` characters; else None."""
    if not isinstance(value, str) or len(value) > limit:
        return None
    try:
        parsed = urlparse(value)
        hostname = parsed.hostname
    except ValueError:
        return None
    if parsed.scheme != 'https' or not hostname or not url_is_storable(value):
        return None
    return value


def looks_nsfw(name: str) -> bool:
    """Whether a name announces adult content (nsfw, 18+, porn), for sources that carry no flag."""
    return isinstance(name, str) and _NSFW.search(name) is not None
