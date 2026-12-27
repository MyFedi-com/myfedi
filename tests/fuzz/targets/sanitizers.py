"""Property checks for the sanitizers of remote HTML, SVG and feed text.

"It did not crash" would pass a sanitizer that returned its input, so each check asserts a property of the output.
Markup properties are asserted on a parsed tree: "javascript:" or " onload=" may legally survive as inert text, which a
substring check would report. A refusal (ValueError, for SVG) is a success.

app.utils.sanitize_svg is not a target: all its input handling is sanitize_svg_bytes, and the rest is covered by
tests/test_utils_security.py.
"""

import re
import xml.etree.ElementTree as ElementTree

from bs4 import BeautifulSoup

from app.utils import allowlist_html, is_valid_xml_utf8, sanitize_svg_bytes
from tests.fuzz.targets._target import Target

# As a WHATWG URL parser does before it reads the scheme: strip leading and trailing C0 controls and space, and remove
# every tab, LF and CR. A check for the literal prefix "javascript:" would miss "\tjava\nscript:".
_URL_LEADING_TRAILING_STRIP = ''.join(chr(c) for c in range(0x21))
_URL_REMOVED_ENTIRELY = str.maketrans('', '', '\t\n\r')

# No attribute named "on..." is on the allowlist, so any that survives is an XSS.
_EVENT_HANDLER_ATTR = re.compile(r'^on.', re.IGNORECASE)


def _resolves_to_scheme(value, schemes) -> bool:
    """Whether a browser would read one of `schemes`, named without the colon, off this attribute value.

    Kept apart from app.utils' own url_scheme, because a check that called the code under test would assert nothing.
    """
    if isinstance(value, list):  # BeautifulSoup's multi-valued attributes
        value = ' '.join(value)
    normalized = value.strip(_URL_LEADING_TRAILING_STRIP).translate(_URL_REMOVED_ENTIRELY).lower()
    return any(normalized.startswith(f'{scheme}:') for scheme in schemes)


def _local_name(name: str) -> str:
    """'href' for ElementTree's '{ns}href'."""
    return name.rpartition('}')[2]


def check_is_valid_xml_utf8(data: bytes) -> None:
    """The regex verdict must equal a per-code-point reading of the XML 1.0 Char production.

    The regex is assembled from a table of ranges, so a slip there would silently accept too much. The bytes and the
    str path must agree, because callers use both.
    """
    result = is_valid_xml_utf8(data)
    assert isinstance(result, bool), f'returned {type(result).__name__}, not bool'

    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        assert result is False, 'input that is not strict UTF-8 was accepted'
        return

    expected = all(
        code_point in (0x9, 0xA, 0xD)
        or 0x20 <= code_point <= 0xD7FF
        or 0xE000 <= code_point <= 0xFFFD
        or 0x10000 <= code_point <= 0x10FFFF
        for code_point in map(ord, text)
    )
    assert result == expected, (
        f'regex said {result}, per-code-point check said {expected}')

    assert is_valid_xml_utf8(text) == result, (
        'the str path and the bytes path disagree about the same characters')


def check_sanitize_svg_bytes(data: bytes) -> None:
    """Sanitized output carries no script, no event handler and no DTD.

    ValueError is the documented refusal; any other exception is a finding. Parsing with ElementTree is safe here
    because it reads the sanitizer's output, after the assertions that no doctype or entity declaration is left.
    """
    try:
        result = sanitize_svg_bytes(data)
    except ValueError:
        return

    assert isinstance(result, bytes), f'returned {type(result).__name__}, not bytes'

    # Safe as raw-byte checks: py-svg-hush escapes '<' in character data and attribute values, so a literal '<!' or
    # '<?' can only be markup.
    lowered = result.lower()
    assert b'<!doctype' not in lowered, 'a doctype survived sanitization'
    assert b'<!entity' not in lowered, 'entity declaration survived sanitization'
    assert b'<?xml-stylesheet' not in lowered, 'stylesheet processing instruction survived sanitization'

    root = ElementTree.fromstring(result)
    for element in root.iter():
        if isinstance(element.tag, str):
            assert _local_name(element.tag) != 'script', 'script element survived sanitization'
        for name, value in element.attrib.items():
            local = _local_name(name)
            assert not _EVENT_HANDLER_ATTR.match(local), (
                f'event handler attribute {local!r} survived sanitization')
            if local in ('href', 'src'):
                # Not data:, which sanitize_svg_bytes keeps for some image types.
                assert not _resolves_to_scheme(value, ('javascript',)), (
                    f'javascript: URL survived sanitization in {local!r}')


def check_allowlist_html(data: bytes) -> None:
    """The XSS boundary for all remote HTML: no script, event handler or script-executing URL survives.

    test_env keeps allowlist_html off the database.
    """
    text = data.decode('utf-8', errors='replace')
    assert_allowlisted(allowlist_html(text, test_env={'fn_string': 'fn-test'}))


def assert_allowlisted(result) -> None:
    """The property of anything that came out of allowlist_html. Other surfaces' checks use it too.

    href is held to it on anchors only: no browser navigates an href on any other element the allowlist lets through.
    data: is not asserted, because blanking it is the app's policy rather than part of this boundary.
    """
    assert isinstance(result, str), f'returned {type(result).__name__}, not str'

    soup = BeautifulSoup(result, 'html.parser')
    assert not soup.find_all('script'), 'script element survived the allowlist'
    for tag in soup.find_all(True):
        for name, value in tag.attrs.items():
            assert not _EVENT_HANDLER_ATTR.match(name), (
                f'event handler attribute {name!r} survived the allowlist')
            if name == 'href' and tag.name == 'a':
                assert not _resolves_to_scheme(value, ('javascript', 'vbscript')), (
                    'script-executing URL survived the allowlist')


# None is timed: they have no backtracking regex of their own, and redos_allowlist_html times allowlist_html's.
TARGETS = [
    Target(name='allowlist_html', check=check_allowlist_html, surface='sanitizers',
           budget_ms=None, needs_app=False),
    Target(name='is_valid_xml_utf8', check=check_is_valid_xml_utf8, surface='sanitizers',
           budget_ms=None, needs_app=False),
    Target(name='sanitize_svg_bytes', check=check_sanitize_svg_bytes, surface='sanitizers',
           budget_ms=None, needs_app=False),
]
