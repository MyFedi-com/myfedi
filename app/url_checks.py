"""What a URL or host name is, and whether it is safe to store, read off the text alone: no request is made."""
from __future__ import annotations

import ipaddress
import re
import unicodedata
from encodings.idna import nameprep
from typing import Optional
from urllib.parse import urlparse

from furl import furl

from app.model_helpers import UNSAFE_URL_SCHEMES, has_unsafe_url_scheme, url_scheme


# Schemes a `src` may never carry out of sanitisation: the href set without 'data'. A data: href is a whole document the
# attacker wrote, but a data: src is only decoded as an image or media and runs no script, and inline images are common.
UNSAFE_SRC_SCHEMES = UNSAFE_URL_SCHEMES - {'data'}


def url_is_storable(url) -> bool:
    """Whether a peer's url may be stored in `Post.url`, which pages render as a bare `href` and we federate on (D1404):
    urlparse reads it, its scheme is not a dangerous one, and a browser visits the host a domain ban would be checked
    for.

    A blocklist of schemes, not an http(s) allowlist: which schemes peers use in link posts is not known."""
    return url_is_parseable(url) and not has_unsafe_url_scheme(url) and _host_reads_alike(url)


# The WHATWG "special" schemes whose host a browser reads by its own rules -- backslash
# as slash, slashes skipped, host percent-decoded and IDNA-mapped. 'file' is special
# too, but a file: url's host is not one a domain ban applies to.
_HOSTED_URL_SCHEMES = frozenset({'http', 'https', 'ws', 'wss', 'ftp'})

# The longest a DNS name can be written (RFC 1035: 255 octets on the wire, 253 characters as text). A url whose
# host is longer names no reachable host, and refusing it before the IDNA checks below bounds their cost, about
# 10 microseconds a character.
MAX_URL_HOST_LENGTH = 253

# The label separators IDNA reads besides '.' (RFC 3490 section 3.1).
_IDNA_LABEL_SEPARATORS = ('\u3002', '\uff0e', '\uff61')

# WHATWG forbidden host code points that urlparse can leave in a hostname (C0 controls and '%' are refused anyway).
_FORBIDDEN_HOST_CHARACTERS = frozenset(' <>^|')

# The WHATWG URL Standard's "ends in a number" test, on a lower-cased last label.
_ENDS_IN_A_NUMBER = re.compile(r'[0-9]+|0x[0-9a-f]*')


def _host_reads_alike(url: str) -> bool:
    """Whether a browser visits the host urlparse reads from `url`, which is the one a domain ban is checked for.

    Refuses, for the special schemes, the shapes the two read differently rather than guessing the browser's host: no
    host ('https:///banned.example'), a backslash in the authority, a '%' in the host, an empty label, a forbidden
    character, a number that is not a dotted-decimal address, or a label IDNA would map to something else. Any host
    longer than MAX_URL_HOST_LENGTH is refused; other schemes are otherwise True."""
    parsed = urlparse(url.lower())
    host = parsed.hostname
    if host and len(host) > MAX_URL_HOST_LENGTH:
        return False
    if url_scheme(url) not in _HOSTED_URL_SCHEMES:
        return True
    if not host or '\\' in parsed.netloc or '%' in host:
        return False
    # IDNA splits labels on these too, so a browser visits banned.example for 'banned\u3002example'. NFKC leaves U+3002
    # alone, so the label checks would pass it.
    if any(stop in host for stop in _IDNA_LABEL_SEPARATORS):
        return False
    # A browser refuses such a url or, for a space at the host's end, strips it and visits the host.
    if any(char in _FORBIDDEN_HOST_CHARACTERS for char in host):
        return False
    # A host whose last label is a number is an IPv4 address to a browser, in decimal, octal or hex and in fewer than
    # four parts: https://2130706433/ is 127.0.0.1. Only the dotted-decimal spelling reads alike.
    if ':' not in host and _ENDS_IN_A_NUMBER.fullmatch(host.rpartition('.')[2]):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
    for label in host.split('.'):
        if not label:
            return False
        try:
            if nameprep(label) != label:
                return False
        except UnicodeError:
            return False
        # nameprep reads Unicode 3.2 and a browser current Unicode (UTS46), so a newer compatibility character
        # ('b\U0001F130nned' is 'banned') passes nameprep unchanged.
        if unicodedata.normalize('NFKC', label).casefold() != label:
            return False
        if any(_is_ignorable_or_unassigned(char) for char in label):
            return False
    return True


# Unicode's Default_Ignorable_Code_Point ranges (DerivedCoreProperties.txt), which UTS46
# drops from a host. Python's unicodedata does not expose the property.
_DEFAULT_IGNORABLE_RANGES = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160),
    (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)


def _is_ignorable_or_unassigned(char: str) -> bool:
    """A host character a browser may drop, or one this Python's tables cannot map."""
    code = ord(char)
    if any(low <= code <= high for low, high in _DEFAULT_IGNORABLE_RANGES):
        return True
    return unicodedata.category(char) in ('Cc', 'Cf', 'Cn', 'Co', 'Cs')


def url_host(url: str) -> Optional[str]:
    """The host furl reads from `url`, or None when it has none or furl refuses to parse it (an unterminated bracket, a
    port that is not a number, a lone surrogate ...). Every refusal is a ValueError; anything else furl raises is a
    defect and is not caught."""
    try:
        return furl(url).host
    except ValueError:
        return None


def url_is_parseable(url) -> bool:
    """Whether urlparse() can read `url` at all. False for a value that is not a str; True for ''.

    For callers that must refuse an unparseable URL: domain_from_url and its siblings answer None or the input for it,
    the same as for a URL with no domain. It checks no scheme, host or length."""
    if not isinstance(url, str):
        return False
    try:
        urlparse(url)
        # domain_from_url parses the lower-cased string, so both must parse: else the url would be stored and skip the
        # banned-domain check.
        urlparse(url.lower())
    except ValueError:
        # An unbalanced IPv6 bracket, two '::' runs, or a netloc that fails urllib's NFKC check.
        return False
    return True


def canonical_host(host: str) -> str:
    """`host` in the form a domain or instance ban is stored and compared in: an IPv6 literal, bracketed or not, in
    ipaddress's compressed form without brackets, so a ban on one spelling matches the others (owner ruling 2026-10-13).
    Anything else, an IPv4 address or a 'host:port' included, is returned unchanged."""
    if ':' not in host:
        return host
    literal = host[1:-1] if host.startswith('[') and host.endswith(']') else host
    try:
        return ipaddress.IPv6Address(literal).compressed
    except ValueError:
        return host


def domain_name_from_url(url: str) -> Optional[str]:
    """The Domain.name a link to `url` is filed, blocked and banned under, or None when it is empty, has no host or
    urlparse refuses it.

    The lower-cased host, an IPv6 literal in canonical_host's form, a trailing dot and a leading 'www.' dropped and
    youtu.be read as youtube.com."""
    if not url:
        return None
    try:
        parsed_url = urlparse(url.lower())
    except ValueError:
        return None
    if not parsed_url.hostname:
        return None
    find_this = canonical_host(parsed_url.hostname.lower().rstrip('.'))   # 'example.com.' is example.com, to a ban too
    if not find_this:
        return None
    if find_this.startswith('www.'):
        find_this = find_this[4:]
    if find_this == 'youtu.be':
        find_this = 'youtube.com'
    return find_this
