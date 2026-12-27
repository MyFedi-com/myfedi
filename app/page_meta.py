"""A page's <title> and <meta name="description">, as search engines read them.

Search engines flag a title under 15 characters and a description outside DESCRIPTION_MIN to DESCRIPTION_MAX (Bing
Webmaster Tools' URL Inspection: "title length less than 15 characters"; "between 25 and 160 characters"). How these are
met:

- the <title> of a page built on a base template ends with the domain's name, "Memes – Example", unless the title
  already names the site (the home and about pages do), and a page with no title is the name alone;
- a description that is missing or shorter than DESCRIPTION_MIN starts with what the page is and where, "Memes, a
  community on Example. You know what to do.", for communities, profiles, posts, tags and topics;
- the descriptions made here are cut at DESCRIPTION_CUT characters, inside the 160 search engines show.

og:title stays the page's own title: a link preview names the site separately (og:site_name).
"""
from __future__ import annotations

import re
from urllib.parse import quote

from flask_babel import _

from app.branding import current_branding
from app.payments.shortcodes import SHORTCODE
from app.storefront import site_page_base
from app.utils import html_to_text, markdown_to_html, shorten_string

TITLE_SEPARATOR = ' – '
DESCRIPTION_MIN = 25
DESCRIPTION_MAX = 160
DESCRIPTION_CUT = 150


def site_name() -> str:
    """The domain's name, as the page header shows it."""
    return current_branding().name or _('PieFed')


def page_title(title: str | None) -> str:
    """The <title> text: `title` then the site's name, or the name alone; a title that already names the site (the
    home page's "Example - a forum", the about page's "About Example") is left as it is."""
    name = site_name()
    if not title:
        return name
    if name.casefold() in title.casefold():
        return title
    return f'{title}{TITLE_SEPARATOR}{name}'


def page_description(text: str | None, context: str) -> str:
    """The description: `text` when it is long enough, else `context` (what the page is and where, from one of the
    `*_context` functions below) followed by whatever text there is; cut at DESCRIPTION_CUT either way."""
    text = (text or '').strip()
    if len(text) >= DESCRIPTION_MIN:
        return shorten_string(text, DESCRIPTION_CUT)
    return shorten_string(f'{context} {text}' if text else context, DESCRIPTION_CUT)


def community_text(community) -> str:
    """A community's description as plain text, for its page's description and its feed's: the rendered HTML's text,
    so Markdown (`*art*`, links, lists) reads as words, not as its markup. Whitespace runs become one space."""
    html = community.description_html or markdown_to_html(community.description)
    return re.sub(r'\s+', ' ', html_to_text(html)).strip()


def community_context(title: str) -> str:
    """What a community's page is, for a description too short to stand alone."""
    return _('%(name)s, a community on %(site)s.', name=title, site=site_name())


def profile_context(name: str) -> str:
    """What a profile page is, for a description too short to stand alone."""
    return _("%(name)s's profile on %(site)s.", name=name, site=site_name())


def post_context(title: str, community_title: str) -> str:
    """What a post's page is, for a description too short to stand alone. A post with no title (a microblog post, say)
    is "A post in ..." rather than ", a post in ...".
    """
    if not title:
        return _('A post in %(community)s on %(site)s.', community=community_title, site=site_name())
    return _('%(name)s, a post in %(community)s on %(site)s.', name=title, community=community_title,
             site=site_name())


def tag_context(display_as: str) -> str:
    """What a tag's page is, for a description too short to stand alone."""
    return _('#%(name)s, a tag on %(site)s.', name=display_as, site=site_name())


def topic_context(name: str) -> str:
    """What a topic's page is, for a description too short to stand alone."""
    return _('%(name)s, a topic on %(site)s.', name=name, site=site_name())


def cms_page_head(page) -> dict:
    """What the page's <head> says of it, for search results and link previews: its own title, the start of its text,
    without payment shortcodes, and its address on the default domain (site_page_base)."""
    text = re.sub(r'\s+', ' ', SHORTCODE.sub('', html_to_text(page.body_html))).strip()
    return {'title': page.title, 'description': shorten_string(text, DESCRIPTION_CUT),
            'canonical': site_page_base() + quote(page.url)}
