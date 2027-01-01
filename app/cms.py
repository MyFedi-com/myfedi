"""The mini CMS: what every page's header and footer link to, and the Donate page a site starts with.

A link is a page's choice (CmsPage.in_header, CmsPage.in_footer). It follows the page's title and URL, and goes when the
page goes, so nothing in a template names /donate.

A page may be for members only (CmsPage.members_only): somebody not logged in is sent to log in instead, and is not
shown links to it. The web's pages ask members_only_refusal first; app.mastodon.about refuses one itself.

A page may instead be open to every visitor (CmsPage.open_to_all): a signed-out visitor reads it without the bot check
(app/anoobis_gate.py reads open_page_urls), as they read the privacy page. It is for pages that outside services must
reach, such as a data-deletion page an app store's reviewers fetch. A page cannot be both; if a row is, members-only
prevails.
"""
from datetime import datetime
from urllib.parse import quote

from flask import current_app, url_for
from flask_login import current_user

from app.extensions import cache, db
from app.models import CmsPage

# Both templates' footers always link to these, whether or not a CMS page has replaced what they show.
FIXED_FOOTER_URLS = frozenset({'/about', '/privacy'})

DONATE_URL = '/donate'
DONATE_TITLE = 'Donate'
DONATE_BODY = """PieFed is free and open-source software while operating without any advertising, monetization, or reliance on venture capital. Your donations are vital in supporting the PieFed development effort, allowing us to expand and enhance PieFed with new features.

<div class="btn-group btn-group-lg"><a class="btn btn-primary" href="https://www.patreon.com/PieFed">Donate using Patreon</a><a class="btn btn-primary" href="https://liberapay.com/PieFed/">Donate using Liberapay</a><a class="btn btn-primary" href="https://ko-fi.com/piefed">Donate using Ko-fi</a></div>

To support this site directly, see the [donation plans](/donations).
"""
DONATE_BODY_HTML = """<p>PieFed is free and open-source software while operating without any advertising, monetization, or reliance on venture capital. Your donations are vital in supporting the PieFed development effort, allowing us to expand and enhance PieFed with new features.</p>
<div class="btn-group btn-group-lg"><a class="btn btn-primary" href="https://www.patreon.com/PieFed" rel="nofollow ugc" target="">Donate using Patreon</a><a class="btn btn-primary" href="https://liberapay.com/PieFed/" rel="nofollow ugc" target="">Donate using Liberapay</a><a class="btn btn-primary" href="https://ko-fi.com/piefed" rel="nofollow ugc" target="">Donate using Ko-fi</a></div>
<p>To support this site directly, see the <a href="/donations" rel="nofollow ugc" target="">donation plans</a>.</p>
"""


@cache.memoize(timeout=3600)
def cms_nav_links(signed_in: bool = False) -> dict:
    """{'header': [...], 'footer': [...]}, each link {'url', 'title'}. Every page render reads this, passing whether
    the visitor is logged in: members-only pages are linked for them alone."""
    pages = CmsPage.query.filter(CmsPage.in_header.is_(True) | CmsPage.in_footer.is_(True)).order_by(CmsPage.id).all()
    if not signed_in:
        pages = [page for page in pages if not page.members_only]
    return {'header': [{'url': page.url, 'title': page.title} for page in pages if page.in_header],
            'footer': [{'url': page.url, 'title': page.title} for page in pages
                       if page.in_footer and page.url not in FIXED_FOOTER_URLS]}


@cache.memoize(timeout=3600)
def open_page_urls() -> frozenset[str]:
    """The URLs of the pages open to every visitor (open_to_all, and not members-only), memoised: the bot challenge's
    gate reads it for every signed-out request no route matches."""
    return frozenset(url for (url,) in db.session.query(CmsPage.url).filter(CmsPage.open_to_all.is_(True),
                                                                             CmsPage.members_only.is_(False)))


def cms_nav_links_changed() -> None:
    """Forget the memoised header and footer links, plans page and open pages. Call it after any CMS page is saved or
    deleted."""
    cache.delete_memoized(cms_nav_links)
    cache.delete_memoized(_plans_page)
    cache.delete_memoized(open_page_urls)


CONNECTIONS_HELP_URL = '/help/connected-accounts'


def connections_help_url() -> str | None:
    """The site's own guide to connecting accounts, or None when it has no page at this address."""
    return CONNECTIONS_HELP_URL if CmsPage.query.filter_by(url=CONNECTIONS_HELP_URL).first() else None


PLANS_SHORTCODE = '[checkout '


@cache.memoize(timeout=3600)
def _plans_page() -> str | None:
    """The URL of the first CMS page with a checkout button, memoised; None when there is none."""
    page = CmsPage.query.filter(CmsPage.body.contains(PLANS_SHORTCODE)).order_by(CmsPage.id).first()
    return page.url if page else None


def plans_page_url(external: bool = False) -> str:
    """Where the plans are bought: the first CMS page with a [checkout N] button in it, else /donations."""
    path = _plans_page()
    if path is None:
        return url_for('payments.donations', _external=external)
    return url_for('main.index', _external=True).rstrip('/') + path if external else path


def members_only_refusal(page: CmsPage):
    """The response for somebody who may not read this page (the login page, then back here), or None if they may."""
    if page.members_only and not current_user.is_authenticated:
        return current_app.login_manager.unauthorized()
    return None


HELP_URL = '/help'


def public_help_pages() -> list[tuple[str, datetime | None]]:
    """The help pages a logged-out reader may open, for the sitemap: /help and every page under it, each with when it
    was last edited (None if never recorded), in URL order."""
    pages = CmsPage.query.filter((CmsPage.url == HELP_URL) | CmsPage.url.startswith(HELP_URL + '/'),
                                 CmsPage.members_only.is_(False))
    newest: dict[str, datetime | None] = {}
    for page in pages:
        url, edited = quote(page.url), page.edited_at or page.created_at
        if url not in newest or (edited is not None and (newest[url] is None or edited > newest[url])):
            newest[url] = edited
    return sorted(newest.items())
