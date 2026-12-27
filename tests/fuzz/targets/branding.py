"""Property checks for a domain's branding on the onion (app/branding.py).

An admin's CSS, sidebar, About and tagline are arbitrary text, and on the onion nothing in them may make a visitor's
browser fetch from another host. The checks hold the scanner (offsite_references), the scrubber (onion_safe) and the
custom CSS's containment (_style_kept_open) to that.

No database and no network: the domain registry is swapped for one with SERVER_NAME alone (_no_domain_rows).
"""

import app.storefront as storefront
from bs4 import BeautifulSoup

from app.branding import Branding, _style_kept_open, offsite_references, onion_safe
from tests.fuzz.targets._target import Target
from tests.fuzz.targets.signatures import _fields, _text
from tests.fuzz.targets.urls import _no_domain_rows
from app import storefront_links

MAX_INPUT = 4096
ONION_HOST = 'fuzzfuzzfuzzfuzz.onion'
_URL_FIELDS = ('logo', 'logo_180', 'logo_152', 'logo_32', 'logo_16', 'logo_dark', 'logo_dark_152')
_HTML_FIELDS = ('description', 'sidebar_html', 'about_html')
_TEXT_FIELDS = ('name', 'default_theme', 'sidebar', 'home_sidebar', 'community_sidebar')


def _branding(data: bytes) -> Branding:
    """A Branding whose fields are length-prefixed slices of `data`."""
    return Branding(*(_text(field) for field in _fields(data[:MAX_INPUT], len(Branding._fields))))


# What a page may write after a field. Kept apart from the scanner's own finishings, so the oracle does not pass by
# sharing them.
_ORACLE_FINISHINGS = ('', '"', "'", ' ', '>', '">', "'>", ' >', '"\'>', ' alt="x">', '</strong></p>', '\n<p>x</p>')


# An element after the field must parse as itself, outside every element a browser reads as text. A reading apart from
# ends_inside_markup's.
_ORACLE_END = '<b id="oracle-end">end</b>'
_TEXT_CONTENT = ('style', 'script', 'textarea', 'title', 'xmp', 'noembed', 'noframes', 'noscript', 'plaintext',
                 'iframe')


def _ends_in_data_state(html: str) -> bool:
    """Whether markup written after `html` would still be read as markup."""
    if html.rfind('<') > html.rfind('>'):
        return False
    soup = BeautifulSoup(html + _ORACLE_END, 'html.parser', on_duplicate_attribute='ignore')
    ends = [tag for tag in soup.find_all('b') if tag.attrs == {'id': 'oracle-end'} and tag.get_text() == 'end']
    return len(ends) == 1 and not any(parent.name in _TEXT_CONTENT for parent in ends[0].parents)


def _offsite_anywhere(branding: Branding) -> list[str]:
    """The off-site references left in each field, as written and with each of the oracle's finishings after it.

    Fields are read one at a time, because no page runs two of them together.
    """
    found = offsite_references(css=branding.additional_css,
                               urls=[getattr(branding, field) for field in _URL_FIELDS], own_host=ONION_HOST)
    for field in _HTML_FIELDS + ('additional_css',):
        for finishing in _ORACLE_FINISHINGS:
            found += offsite_references(html=getattr(branding, field) + finishing, own_host=ONION_HOST)
    return found


def check_branding_offsite_scan(data: bytes) -> None:
    """Random CSS, HTML and a URL: the scanner lists distinct references, each naming a host other than the onion's."""
    css, html, url = (_text(field) for field in _fields(data[:MAX_INPUT], 3))
    with _no_domain_rows():
        found = offsite_references(css=css, html=html, urls=[url], own_host=ONION_HOST)
        assert isinstance(found, list) and all(isinstance(reference, str) for reference in found)
        assert len(found) == len(set(found)), f'a reference listed twice: {found!r}'
        for reference in found:
            host = storefront_links.browser_host(reference)
            assert host and host != ONION_HOST, f'{reference!r} is not off the onion'


def check_branding_onion_safe(data: bytes) -> None:
    """After onion_safe nothing loads off the onion and no field ends inside markup; plain text fields are untouched."""
    branding = _branding(data)
    with _no_domain_rows():
        safe = onion_safe(branding, ONION_HOST)
        assert isinstance(safe, Branding)
        left = _offsite_anywhere(safe)
    assert left == [], f'off the onion after onion_safe: {left!r}'
    for field in _HTML_FIELDS + ('additional_css',):
        assert _ends_in_data_state(getattr(safe, field)), f'{field} still ends inside markup: {getattr(safe, field)!r}'
    for field in _TEXT_FIELDS:
        assert getattr(safe, field) == getattr(branding, field), f'{field} changed'
    for field in _URL_FIELDS:
        assert getattr(safe, field) in (getattr(branding, field), ''), f'{field} rewritten, not dropped'


def check_branding_style_kept_open(data: bytes) -> None:
    """The custom CSS can never close the `<style>` element that pages write it in."""
    branding = _branding(data)
    kept = _style_kept_open(branding)
    assert '</' not in kept.additional_css, f'{kept.additional_css!r} can close its style element'
    assert kept._replace(additional_css=branding.additional_css) == branding, 'a field other than the CSS changed'


TARGETS = [
    Target(name='branding_offsite_scan', check=check_branding_offsite_scan, surface='branding', budget_ms=None,
           needs_app=True),
    Target(name='branding_onion_safe', check=check_branding_onion_safe, surface='branding', budget_ms=None,
           needs_app=True),
    Target(name='branding_style_kept_open', check=check_branding_style_kept_open, surface='branding', budget_ms=None,
           needs_app=False),
]
