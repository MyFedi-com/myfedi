"""What each domain looks like: its name, description, taglines, logos, theme, CSS, sidebar and about text, and the
order of its sidebars' boxes.

A domain's branding is part of its configuration (app.domain_config): a sister domain's `DomainConfig` row holds only
what it sets, and a field it leaves NULL or blank is the default domain's, except the sized copies and dark version of
a logo it has replaced.

On the onion storefront nothing in a page may load from another host, as that would show the visitor's activity to it.
So this file also finds off-site references in custom CSS and HTML, read as a browser reads them, and removes them
(`onion_safe`).
"""
from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
import re
import secrets
from typing import NamedTuple

from bs4 import BeautifulSoup
from bs4.element import Stylesheet
from flask import current_app

from app.extensions import db
from app.log_scrub import ONION_SAFE   # these lines name the site's own settings and host, never a visitor
# The modules, not the names: app.storefront imports this module to clear its memo, so whichever of the two is imported
# first finds the other mid-import (import cycle: storefront)
import app.domain_config as domain_config
import app.models as models
import app.storefront as storefront
from app import storefront_links
from app.utils import allowlist_html


class Branding(NamedTuple):
    """One domain's look, every blank field ''. Pages get it from `current_branding`, never by building one.

    `taglines` is one a line; `tagline` picks one. `sidebar` is the Markdown that `sidebar_html` is made from, used as
    text in page descriptions. The two `*_sidebar` orders are app/sidebar.py's, a hidden box marked. The logos with a
    number are its square copies by size.
    """
    name: str
    description: str
    taglines: str
    logo: str
    logo_180: str
    logo_152: str
    logo_32: str
    logo_16: str
    logo_dark: str
    logo_dark_152: str
    default_theme: str
    additional_css: str
    sidebar: str
    sidebar_html: str
    about_html: str
    home_sidebar: str
    community_sidebar: str

    @property
    def header_logo(self) -> str:
        """What the header shows: an SVG logo as uploaded, else its 152 pixel copy, else PieFed's."""
        return _header_image(self.logo, self.logo_152) or PIEFED_LOGO

    @property
    def header_logo_dark(self) -> str:
        """What the header shows in dark mode: the dark logo, chosen as `header_logo` chooses, else `header_logo`."""
        return _header_image(self.logo_dark, self.logo_dark_152) or self.header_logo

    @property
    def tagline_list(self) -> list[str]:
        """The taglines, one a line, each trimmed, blank lines skipped."""
        return [line.strip() for line in self.taglines.splitlines() if line.strip()]

    @property
    def tagline(self) -> str:
        """One of the taglines at random, or '' when there are none. Each read picks again, so a template reads it
        once."""
        taglines = self.tagline_list
        return secrets.choice(taglines) if taglines else ''

    @property
    def embed_logo(self) -> str:
        """What an embedded post shows: the logo of at most 100 pixels (or an SVG), else PieFed's."""
        return self.logo or PIEFED_LOGO

    @property
    def embed_logo_dark(self) -> str:
        """What an embedded post shows in dark mode: the dark logo, else `embed_logo`."""
        return self.logo_dark or self.embed_logo


PIEFED_LOGO = '/static/images/piefed_logo_full_t_300x300.svg'
DERIVED_FIELDS = ('header_logo', 'header_logo_dark', 'embed_logo', 'embed_logo_dark', 'tagline_list', 'tagline')


def _header_image(logo: str, logo_152: str) -> str:
    """The image a header shows of a logo: an SVG as uploaded, as it scales, else the 152 pixel copy."""
    return logo if logo.lower().endswith('.svg') else logo_152


def own_value(domain: storefront.DomainInfo, field: str) -> str:
    """`domain`'s own non-blank `field`, else '', never one inherited from the default domain. For what other servers
    and clients read: nothing a sister domain publishes may name the primary domain.
    """
    row = domain_config.own_row(domain)
    return (getattr(row, field) if row is not None else None) or ''


def branding_for(domain: storefront.DomainInfo) -> Branding:
    """The values `domain` shows: its configuration's (app.domain_config), each blank one ''."""
    values = domain_config.effective(domain)
    return Branding(*(values[field] or '' for field in Branding._fields))


def current_branding() -> Branding:
    """The request's domain's branding, as its pages show it. Pages must read branding only through this, so that
    nothing off-site gets past it on the onion."""
    domain = storefront.current_storefront()
    effective = _description_cleaned(_style_kept_open(branding_for(domain)))
    return _onion_safe(effective, domain.domain) if domain.is_onion else effective


def _style_kept_open(branding: Branding) -> Branding:
    r"""`branding` with its custom CSS unable to close the `<style>` element pages write it in: each `</` becomes `<\/`,
    which CSS reads as `</` and HTML does not read as an end tag.
    """
    if '</' not in branding.additional_css:
        return branding
    return branding._replace(additional_css=branding.additional_css.replace('</', '<\\/'))


def _description_cleaned(branding: Branding) -> Branding:
    """`branding` with only the tags a post may have left in its description, which pages write as HTML. Whoever may edit
    a domain's branding is not trusted to run a script on it. One with no tag stays as it is.
    """
    if '<' not in branding.description:
        return branding
    return branding._replace(description=allowlist_html(branding.description))


_URL_FIELDS = ('logo', 'logo_180', 'logo_152', 'logo_32', 'logo_16', 'logo_dark', 'logo_dark_152')
_HTML_FIELDS = ('description', 'sidebar_html', 'about_html')
# What a browser loads as soon as it parses the element, without the visitor following anything: never an `a`'s href
_LOADING_ATTRS = frozenset({'src', 'poster', 'data', 'background', 'xlink:href'})
_LOADING_HREF_TAGS = frozenset({'base', 'image', 'use', 'feimage'})   # html.parser lower-cases tag names
# A `<link>` loads (or connects to) its href for these: stylesheets, icons and resource hints, never a canonical or
# alternate link, which only names a page
_LOADING_RELS = frozenset({'stylesheet', 'icon', 'apple-touch-icon', 'apple-touch-icon-precomposed', 'mask-icon',
                           'manifest', 'preload', 'modulepreload', 'prefetch', 'prerender', 'preconnect',
                           'dns-prefetch'})


# Some of the ways the page's own markup can finish a tag a field leaves open: as it stands, after a closed quote of
# either kind, or after an unquoted value. For naming what the finished tag would load; the onion drops such a field
# whole (`ends_inside_markup`).
_PAGE_FINISHINGS = ('>', '">', "'>", ' >')


_SWALLOWING = frozenset({'style', 'script', 'textarea', 'title', 'xmp', 'noembed', 'noframes', 'noscript', 'plaintext',
                         'iframe'})
_SENTINEL = 'data-end-sentinel'


def ends_inside_markup(text: str) -> bool:
    """Whether `text` ends anywhere but data state (in a tag, a quoted value, a comment, or a raw-text or RCDATA
    element), so the page's own markup after it would be read as part of it.

    First the cheap test, its last '<' after its last '>'. Then the parser's answer: a sentinel element of a fresh token
    after `text` must parse as a real one, inside no element whose content is text."""
    if '<' not in text:
        return False
    if text.rfind('<') > text.rfind('>'):
        return True
    token = secrets.token_hex(8)
    soup = BeautifulSoup(f'{text}<i {_SENTINEL}="{token}"></i>', 'html.parser', on_duplicate_attribute='ignore',
                         multi_valued_attributes=None)
    found = [tag for tag in soup.find_all('i') if tag.attrs == {_SENTINEL: token}]
    return len(found) != 1 or any(parent.name in _SWALLOWING for parent in found[0].parents)


def _scan_finished(html: str, own_host: str) -> list[str]:
    """The off-site loads in `html` followed by each of `_PAGE_FINISHINGS`."""
    return [url for finishing in _PAGE_FINISHINGS for url in _scan_html(html + finishing, own_host)[1]]


def _offsite(url: str, own_host: str) -> bool:
    """Whether a browser on `own_host` would load `url` from another host. A URL whose host cannot be read counts as
    off-site.
    """
    host = storefront_links.browser_host(url)
    return bool(host) and host != own_host   # UNMAPPABLE is never a host of ours


def _scan_css(css: str, own_host: str) -> tuple[str, list[str]]:
    """`css` with each off-site URL emptied in place (`url()`, `@import ""`: an empty URL loads nothing), and those
    URLs. `css` itself when it has none."""
    text, spans = storefront_links._css_url_spans(css)
    found, out, last = [], [], 0
    for start, end, url in spans:
        if _offsite(url, own_host):
            found.append(url)
            out.append(text[last:start])
            last = end
    return (''.join(out) + text[last:] if found else css), found


_CSS_ATTRS = frozenset({'style', 'fill', 'stroke', 'mask', 'filter', 'clip-path', 'marker-start', 'marker-mid',
                        'marker-end', 'cursor'})
_SRCSET_ATTRS = frozenset({'srcset', 'imagesrcset'})
# A refresh's content (HTML "shared declarative refresh steps"): a time, a separator, `url=` optionally, the URL
# optionally quoted. Every part is optional, so it always matches.
_REFRESH = re.compile(r'\s*[\d.]*\s*[;,]?\s*(?:url\s*=\s*)?(["\']?)([^"\']*)', re.IGNORECASE)


def _refresh_url(tag, name: str, value: str) -> list[str]:
    """The URL a `<meta http-equiv=refresh>` sends the browser to, as a one-item list; [] for any other attribute."""
    if tag.name != 'meta' or name != 'content' or tag.get('http-equiv', '').lower() != 'refresh':
        return []
    return [_REFRESH.match(value)[2].strip()]


def _loads_href(tag) -> bool:
    """Whether a browser fetches this element's `href` by itself, rather than when the visitor follows it."""
    if tag.name == 'link':
        return bool(_LOADING_RELS & set(tag.get('rel', '').lower().split()))
    return tag.name in _LOADING_HREF_TAGS


def _scan_attribute(tag, name: str, value: str, own_host: str) -> tuple[str | None, list[str]]:
    """An attribute's value with its off-site loads gone (None: drop the attribute), and those URLs."""
    if name in _CSS_ATTRS:
        return _scan_css(value, own_host)
    if name in _SRCSET_ATTRS:
        urls = [value[start:end] for start, end in storefront_links._srcset_urls(value)]
    elif name in _LOADING_ATTRS or (name == 'href' and _loads_href(tag)):
        urls = [value]
    else:
        urls = _refresh_url(tag, name, value)
    return None, [url for url in urls if _offsite(url, own_host)]


def _scan_html(html: str, own_host: str) -> tuple[str, list[str]]:
    """`html` with each off-site load removed: the attribute that names it, or the URL inside a `style` attribute or
    `<style>` element. `html` itself, never re-serialised, when it has none."""
    soup = BeautifulSoup(html, 'html.parser', on_duplicate_attribute='ignore', multi_valued_attributes=None)
    found = []
    for tag in soup.find_all(True):
        for name, value in list(tag.attrs.items()):
            kept, offsite = _scan_attribute(tag, name, value, own_host)
            if offsite:
                found += offsite
                if kept is None:
                    del tag[name]
                else:
                    tag[name] = kept
        if tag.name == 'style':
            kept, offsite = _scan_css(tag.string or '', own_host)
            if offsite:
                found += offsite
                tag.string.replace_with(Stylesheet(kept))
    return (soup.decode(formatter=storefront_links._FORMATTER) if found else html), found


def onion_url(domain: storefront.DomainInfo, url: str) -> str:
    """`url` as `domain`'s pages may name it: '' when `domain` is the onion and `url` is off it, else `url`. For a URL
    not read from `current_branding()` (the manifest's inherited icons)."""
    return '' if domain.is_onion and _offsite(url, storefront.normalise_host(domain.domain)) else url


def offsite_references(css: str = '', html: str = '', urls: Iterable[str] = (), own_host: str = '') -> list[str]:
    """Every reference a browser would fetch from a host other than `own_host`, once each, in order: in `css`, its
    `url(...)` and `@import` targets; in `html`, what loads by itself, never a plain link or a canonical or alternate
    `<link>`; and each of `urls`. `html` is also read followed by each of `_PAGE_FINISHINGS`. With no `own_host`, every
    reference that names a host."""
    own_host = storefront.normalise_host(own_host)
    found = _scan_css(css, own_host)[1] + _scan_html(html, own_host)[1] + _scan_finished(html, own_host) + \
        [url for url in urls if _offsite(url, own_host)]
    return list(dict.fromkeys(found))


def onion_safe(branding: Branding, own_host: str) -> Branding:
    """`branding` with every off-site reference removed, each removal logged at info; `branding` itself when it has
    none. A logo or icon URL becomes ''. CSS and HTML lose only the reference, except a field that ends inside markup,
    or whose tag finished by the page loads off the onion, or CSS holding markup that does: it goes whole. The Markdown
    `sidebar` stays: pages show it as text."""
    host = storefront.normalise_host(own_host)
    changes, dropped = {}, []
    for field in _URL_FIELDS:
        if _offsite(getattr(branding, field), host):
            changes[field] = ''
            dropped.append((field, getattr(branding, field)))
    for field, scan in [('additional_css', _scan_css)] + [(field, _scan_html) for field in _HTML_FIELDS]:
        kept, offsite = scan(getattr(branding, field), host)
        if offsite:
            changes[field] = kept
            dropped += [(field, url) for url in offsite]
    # What the page writes after a field left inside markup finishes it in ways no scan of the field can know: the field
    # goes whole. The CSS is read as HTML as well, in case its style element is ever closed.
    unfinished = []
    for field in _HTML_FIELDS + ('additional_css',):
        value = changes.get(field, getattr(branding, field))
        markup = _scan_html(value, host)[1] if field == 'additional_css' else []
        markup += _scan_finished(value, host)
        if ends_inside_markup(value):
            unfinished.append(field)
            changes[field] = ''
        elif markup:
            changes[field] = ''
        dropped += [(field, url) for url in markup]
    for field in unfinished:
        current_app.logger.info('branding: %s dropped on %s: it ends inside an unfinished tag or other markup', field, host,
                                   extra=ONION_SAFE)
    for field, url in dict.fromkeys(dropped):
        current_app.logger.info('branding: %s dropped from %s on %s: off-site on the onion', url, field, host,
                                   extra=ONION_SAFE)
    return branding._replace(**changes) if changes else branding


# Keyed by the value itself, so nothing needs clearing: each worker scans an onion branding, and logs its removals, once
_onion_safe = lru_cache(maxsize=16)(onion_safe)



def onion_safe_css(css: str, own_host: str, what: str) -> str:
    """`css`, a stylesheet served on the onion as a file of its own, with each off-site `url()` and `@import` target
    emptied, each logged at info as dropped from `what`."""
    host = storefront.normalise_host(own_host)
    kept, offsite = _scan_css(css, host)
    for url in dict.fromkeys(offsite):
        current_app.logger.info('branding: %s dropped from %s on %s: off-site on the onion', url, what, host,
                                extra=ONION_SAFE)
    return kept
