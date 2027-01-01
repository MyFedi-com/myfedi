"""The bot challenge (app/anoobis.py) in front of every page a signed-out client asks for, not only the views that carry
`check_anoobis`: crawlers that never solve it would otherwise read the pages nobody had decorated (the home page and its
paging, the community and topic lists, CMS pages).

Denying by default, as app/login_gate.py does: every GET or HEAD from a signed-out client goes through
`anoobis.decision()` unless it is one of these:

- what login_gate opens on every storefront (`OPEN`): signing up and in, the about and privacy pages, the challenge
  itself, robots.txt, health checks, webhooks, static files; so a visitor without JavaScript can still sign in, as the
  challenge page tells them to;
- the challenge's hidden link (`main.anoobis_more`), which decides for itself;
- a customizer preview's nested request for its owner's page (login_gate `_previewing`), made with nobody signed in once
  `app.tokens.preview.render` has checked the preview's signature;
- what other software reads with no browser: ActivityPub (the federation blueprint, and the pages that answer it with a
  document when asked for one), the APIs (`/api/`, and the app blueprints in MACHINE_BLUEPRINTS), RSS feeds and other
  views that check their own token (`has_own_login_gate`), `/.well-known/`.

An exempt request, and any request but a GET or HEAD, from an ancient browser (the classifier's `/v1/ancient`) goes to
the tarpit all the same, unless `anoobis.ancient_elsewhere` leaves it out (a pass, a token) or it is for a page's own
files or the hidden link. On the sign-in and sign-up pages any other signal the classifier answers with does the same.

A request no route matches is guarded too, since the 404 handler serves CMS pages whatever the request asks for: only a
path under UNROUTED_OPEN, or exactly the URL of a CMS page an admin opened to every visitor (`app.cms.open_page_urls`),
is not. An ActivityPub Accept header does not open one (anybody can send it, and the CMS page
would still be served). `decision()` lets a client with a pass, a member and an onion visitor through, and with a
classifier, a verified search engine. It is asked once per request: the answer is kept in `g.anoobis_decision`, which
`check_anoobis` on a view uses rather than asking (and counting a verdict) again.
"""
from __future__ import annotations

from flask import current_app, g, make_response, redirect, request, url_for
from flask_login import current_user

from app import anoobis
from app.cms import open_page_urls
from app.login_gate import AP_DOCUMENTS, FEDERATION, FEDERATION_BLUEPRINT, FEDERATION_PAGES, OPEN, _previewing
from app.utils import is_activitypub_request

OPEN_HERE = OPEN | {'main.anoobis_more'}
MACHINE_BLUEPRINTS = frozenset({'oauth_server', 'mastodon', 'peertube', 'lemmy', 'lemmy_v4', 'gpodder', 'tokens',
                                'onion_media', 'c2s_video'})
UNROUTED_OPEN = ('/api/', '/static/', '/.well-known/', '/nodeinfo/')


def _exempt() -> bool:
    """Whether this request is one of the exceptions the file header lists. It reads the endpoint, not the Accept header
    alone, so nobody opens a page by claiming to be a server.
    """
    if request.path.startswith('/api/') or request.path.startswith('/.well-known/'):
        return True
    endpoint = request.endpoint
    if endpoint is None:
        return request.path.startswith(UNROUTED_OPEN) or request.path in open_page_urls()
    if endpoint in OPEN_HERE or endpoint.split('.')[0] in MACHINE_BLUEPRINTS or endpoint in FEDERATION:
        return True
    if endpoint.split('.')[0] == FEDERATION_BLUEPRINT:
        return endpoint not in FEDERATION_PAGES or is_activitypub_request()
    if endpoint in AP_DOCUMENTS and is_activitypub_request():
        return True
    return getattr(current_app.view_functions.get(endpoint), 'has_own_login_gate', False)


# The files a page loads are as cheap to serve as the tarpit's redirect; the challenge's hidden link decides for itself.
NOT_ASKED = frozenset({'static', 'bootstrap.static', 'onion_media.onion_media', 'c2s_video.c2s_video', 'custom_themes.stylesheet',
                       'custom_themes.script', 'custom_themes.theme_file', 'main.anoobis_more'})


def next_target() -> str:
    """Where the challenge sends the client back to: this path with its query (a list's page, say)."""
    return request.full_path if request.query_string else request.path


def challenge_signed_out():
    """before_request: None lets the request through; otherwise a redirect to the challenge or the tarpit. An htmx
    request gets its redirect as HX-Redirect, so the whole page goes, not a menu."""
    if _previewing():   # a customizer preview's own page: its signature was the check, and a decorated view asks no more
        g.anoobis_decision = anoobis.PAGE
        return None
    if not current_app.config['ANOOBIS'] or not current_user.is_anonymous:
        return None
    if request.method not in ('GET', 'HEAD') or _exempt():
        # A POST is sent on with a 303, so the client asks the tarpit with a GET.
        if request.endpoint in NOT_ASKED or not anoobis.ancient_elsewhere():
            return None
        return _send(anoobis.tarpit_url(), 303 if request.method not in ('GET', 'HEAD') else 302)
    outcome = g.anoobis_decision = anoobis.decision()
    if outcome == anoobis.PAGE:
        return None
    return _send(anoobis.tarpit_url() if outcome == anoobis.TARPIT else url_for('main.anoobis', next=next_target()))


def _send(target: str, status: int = 302):
    """A redirect to `target`; for an htmx request, an empty 204 with HX-Redirect, which moves the whole page."""
    if request.headers.get('HX-Request'):
        response = make_response('', 204)
        response.headers['HX-Redirect'] = target
        return response
    return redirect(target, status)
