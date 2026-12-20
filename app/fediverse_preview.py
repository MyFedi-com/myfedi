"""A link preview for fediverse servers on a domain that requires login to browse
(spec 2026-12-20-fediverse-link-preview-design.md).

A Lemmy, Mastodon or Friendica server fetches a linked page signed out, with no HTTP signature, and reads its Open
Graph tags to build a preview. On a members-only domain that fetch used to get the login page, which the server then
showed its members in place of the community or profile linked.

Anyone can send a fediverse User-Agent, so whatever this page shows is in effect public. It shows only what an
unsigned ActivityPub fetch of the same actor already shows, whether or not secure mode is on: the actor's handle (its
`preferredUsername` on this host) and the site's name (NodeInfo's `metadata.nodeName`). The caller decides that the
actor is one such a fetch serves (F1, §3); this module decides that the request is one to answer with a preview.
"""
from flask import g, make_response, render_template, request
from flask_login import current_user

from app.storefront import current_storefront
from app.usage_stats import FEDIVERSE_SUFFIX, agent_family
from app.utils import is_activitypub_request, login_required_here


def wants_preview() -> bool:
    """Whether the current request is a fediverse server's signed-out fetch of a page on a members-only domain that
    federates (F1). A HEAD, an ActivityPub request, a signed-in reader, an open domain or one that does not federate
    is answered as before (F4)."""
    if request.method != 'GET' or is_activitypub_request() or current_user.is_authenticated:
        return False
    if not login_required_here() or not current_storefront().federates:
        return False
    return agent_family(request.user_agent.string).endswith(FEDIVERSE_SUFFIX)


def preview_response(handle: str, description: str):
    """The preview page (F2), never stored by a cache and varying by User-Agent (F3): a browser asking for the same
    URL is sent to the login page."""
    page = render_template('fediverse_preview.html', handle=handle, description=description,
                           site_name=g.site.name, url=request.base_url)
    response = make_response(page, 200)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Vary'] = 'Accept, User-Agent'
    return response
