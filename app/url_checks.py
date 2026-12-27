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


# Schemes a `src` may never carry out of sanitisation.
#
# The same set MINUS 'data', because href and src are not the same control:
#
# * A data: href is a whole document the attacker wrote, reached by top-level
#   navigation. Blocked.
# * A data: src is decoded as an image, or as media for video/source. Browsers
#   render an <img> in a NON-SCRIPTED context, so even data:image/svg+xml cannot
#   run script through it, and data:text/html in an <img> is not a document at
#   all - it is a decode failure. Against that inertness stands a real cost:
#   inline data: images are an ordinary way to embed a small image, and
#   allowlist_html is the sanitisation boundary for every federated post,
#   comment, profile field and community description, so blanking them would
#   silently destroy legitimate remote content. PieFed already takes this
#   position in sanitize_svg_bytes, which passes keep_data_url_mime_types for
#   image/jpeg|png|gif|webp|avif. So: permitted.
#
# Derived from UNSAFE_URL_SCHEMES rather than written out again, so a scheme
# added above is blocked in both places by default and only the deliberate
# exception needs stating.
UNSAFE_SRC_SCHEMES = UNSAFE_URL_SCHEMES - {'data'}


def url_is_storable(url) -> bool:
    """Whether a peer's url may be stored in `Post.url` at all.

    D1404. `Post.url` is rendered as a bare `href` in ten templates --
    `post/_post_full.html:8`, five sites in `post/post_teaser/_macros.html`, four in
    `post/_post_teaser_masonry.html`, two of which also make it an `img src` -- and
    `post_to_page` (app/activitypub/util.py:174) federates it back out again as a Link
    attachment. The only guard between a peer's attachment url and all of that was
    `url_is_parseable`, whose docstring says outright that it checks no scheme, so

        {"attachment": [{"type": "Link", "href": "javascript:alert(document.domain)"}]}

    was stored verbatim and clicked from the post page. Measured for all six attachment
    shapes this codebase reads (Lemmy's `href`, NodeBB's `url`, Mastodon's Document,
    WordPress's Audio, PixelFed's Image, a.gup.pe's dict) and through
    `update_post_from_activity`, which replaced an already-stored `https://` url with it.

    THE SET IS THE HREF BLOCKLIST, NOT AN http(s) ALLOWLIST, and the reason is the one
    recorded at UNSAFE_URL_SCHEMES: this is a url REMOTE software chose, and allowlisting
    means auditing every scheme that legitimately appears in a link post across the
    fediverse. All four local producers of `Post.url` do require `^https?://`
    (`CreateLinkForm.link_url`, `CreateVideoForm.video_url`, and the two Event fields),
    so the allowlist is defensible here and would be strictly stronger -- but taking it
    needs evidence about what peers actually send, and getting it wrong silently drops
    real links from every remote instance. The blocklist closes the hole with no such
    risk. Upgrading it later is a separate piece of work with its own evidence.

    Parseability is tested first and kept: it is what stops `domain_from_url` returning
    None into a `.banned` dereference at three of the four call sites, and the scheme
    test is about a different failure.
    """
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
    """Whether a browser visits the host `domain_from_url` reads from `url`.

    The ban check in `new_post` bans by `urlparse(url.lower()).hostname`, and for the
    special schemes a browser reads a different host from some urls that string can
    hold: 'https:///banned.example' (urlparse: no host), 'https://banned.example\\@good.example'
    (urlparse: good.example), 'https://banned%2Eexample', a fullwidth letter, a trailing
    dot. Each of those got a link to a banned domain stored and linked from the post page.

    Refuses the shapes, not a guess at the host the browser picks: no host, a backslash
    in the authority, a '%' in the host, an empty label, or a label IDNA would map to
    something else. Other schemes are answered True -- they have no such host -- unless
    their host, like any, is longer than MAX_URL_HOST_LENGTH.
    """
    parsed = urlparse(url.lower())
    host = parsed.hostname
    if host and len(host) > MAX_URL_HOST_LENGTH:
        return False
    if url_scheme(url) not in _HOSTED_URL_SCHEMES:
        return True
    if not host or '\\' in parsed.netloc or '%' in host:
        return False
    # IDNA splits labels on the ideographic, fullwidth and halfwidth full stops as well as '.', so a browser visits
    # banned.example for 'banned\u3002example', which urlparse reads as one label. NFKC maps the latter two to
    # '.' and U+3002, but U+3002 maps to itself and would pass every label check below.
    if any(stop in host for stop in _IDNA_LABEL_SEPARATORS):
        return False
    # A host holding a WHATWG forbidden host code point urlparse can leave in one: a browser refuses such a url, or,
    # for a space at its very end ('https://banned.example '), strips it first and visits banned.example.
    if any(char in _FORBIDDEN_HOST_CHARACTERS for char in host):
        return False
    # A host whose last label is a number is an IPv4 address to a browser, which reads decimal, octal and hex parts
    # and fewer than four of them: https://2130706433/ and https://0x7f.1/ both visit 127.0.0.1, and urlparse reads
    # the text. Only the dotted-decimal spelling, which ipaddress alone accepts, reads alike.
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
        # nameprep reads Unicode 3.2; a browser maps by UTS46 on current Unicode, so a
        # newer compatibility character ('b\U0001F130nned' is 'banned') or a newer
        # default-ignorable one passes nameprep unchanged and still reaches another host.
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
    """The host furl reads from `url`, or None when furl refuses to parse it.

    furl reports every parse refusal by raising ValueError, and it refuses more
    than IPv6 literals: an unterminated bracket ('http://['), a bracketed value
    that is not an address ('http://[zzz]'), a port that is not a number
    ('http://example.com:notaport/') and a host holding characters it will not
    accept ('http://%zz/') are four separate refusals, all ValueError.

    allowlist_html called furl unguarded, purely to read .host for the
    instance_domains comparison, so a single anchor with an unparseable
    authority raised out of the sanitisation boundary and took the whole
    federated document with it. A URL whose host cannot be parsed has no host,
    so it cannot be one of our instances: None is the honest answer and it is
    the same answer furl already gives for a URL with no authority at all
    (mailto:, a bare path), which the caller already handles.

    Only ValueError is caught, deliberately narrowly: anything else furl raises
    is a new defect and should surface with its own traceback rather than be
    swallowed here. That covers every refusal found by probing furl with 200,000
    random short strings plus targeted malformed URLs. The one exotic spelling
    that turned up, UnicodeEncodeError from the idna codec on a lone surrogate
    in the host: a lone-surrogate escape in remote JSON decodes to exactly
    such a string. It is caught too, because UnicodeEncodeError is itself a
    subclass of ValueError.
    """
    try:
        return furl(url).host
    except ValueError:
        return None


def url_is_parseable(url) -> bool:
    """Whether urlparse() can read `url` at all, without raising.

    This is an INGRESS check, and it exists because the guards that stop
    urlparse's ValueError escaping (domain_from_url, remove_tracking_from_link,
    fixup_url, ...) all return a safe value instead. That is right for those
    functions, but it means "no domain" and "not a URL at all" arrive at their
    callers as the same answer -- so a caller that has to REFUSE an unparseable
    URL cannot tell the two apart from the return value and has to ask here
    first.

    Deliberately narrow: it answers only "does urlparse accept this", not "is
    this a good URL". No scheme check, no host check, no length check -- those
    belong to the callers that want them, and widening this predicate would
    reject legitimate URLs (ports, userinfo, IDN and percent-encoded hosts all
    parse fine and must keep passing). A non-str is not parseable; the empty
    string is, and callers that care about emptiness already say so.
    """
    if not isinstance(url, str):
        return False
    try:
        urlparse(url)
        # domain_from_url parses url.lower(), not the raw string, and every
        # caller of this predicate hands the same string to it. Checking only
        # one of the two would let a string that diverged between them be
        # stored AND skip the banned-domain check, since domain_from_url would
        # return None for it. No divergent shape is known -- raw and lowered
        # agree for every case-changing codepoint in Python's Unicode tables,
        # which tests/test_unparseable_url_ingress.py sweeps -- so this costs
        # nothing today and removes the need to keep re-deriving that.
        urlparse(url.lower())
    except ValueError:
        # The shapes urlparse itself refuses: an unbalanced IPv6 bracket
        # ('https://youtube.com[abc'), two '::' runs in an address, a netloc
        # that fails urllib's NFKC confusability check.
        return False
    return True


def canonical_host(host: str) -> str:
    """`host` in the form a domain or instance ban is stored and compared in.

    An IPv6 literal, bracketed or not, becomes ipaddress's compressed form WITHOUT brackets, because that is how
    every stored name holds one: domain_from_url and inbox_domain store urlparse(...).hostname, which drops them.
    A browser reads [0:0::1], [0:0:0:0:0:0:0:1] and [::1] as one address, so a ban on one spelling has to match
    the others (owner ruling 2026-10-13). Anything else, an IPv4 address or a 'host:port' included, is returned
    unchanged.
    """
    if ':' not in host:
        return host
    literal = host[1:-1] if host.startswith('[') and host.endswith(']') else host
    try:
        return ipaddress.IPv6Address(literal).compressed
    except ValueError:
        return host


def domain_name_from_url(url: str) -> Optional[str]:
    """The Domain.name a link to `url` is filed, blocked and banned under, or None when it has no host.

    The host as urlparse reads it from the lower-cased url, an IPv6 literal in canonical_host's form, a trailing
    dot and a leading 'www.' dropped and youtu.be read as youtube.com.
    """
    if not url:
        # See is_image_url for why this is a conditional. This one does not even
        # reach urlparse: url.lower() on None is AttributeError, which no
        # ValueError handler sees either. None is the answer this already gives
        # for a url whose host it cannot determine, and every caller in app/
        # writes `if domain:` before dereferencing it.
        return None
    try:
        parsed_url = urlparse(url.lower())
    except ValueError:
        # urlparse itself refuses some netlocs a person can put in the URL box:
        # an unbalanced IPv6 bracket ('https://[::1/x'), an address with two
        # '::' runs, or a host that fails its NFKC confusability check. No host
        # could be determined, which is the same answer the hostless case below
        # gives.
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
