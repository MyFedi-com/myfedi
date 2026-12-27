"""Discovery routes on the main blueprint."""
from flask import abort, flash, redirect, request, url_for
from flask_babel import _
from flask_login import current_user

from app.extensions import db
from app.activitypub.util import find_actor_or_create, resolve_remote_post_from_search
from app.discovery import KIND_COMMUNITY
from app.discovery.backfill import backfill_in_progress, queue_backfill
from app.discovery.credits import podcast_byline
from app.discovery.external_search import clean_video_url
from app.discovery.filters import host_is_excluded
from app.discovery.media import platform_of
from app.discovery.sources import is_hostname
from app.main import bp
from app.post.util import hosted_post_for_viewer
from app.storefront import is_hosted_uri
from app.models import Community, User
from app.tables.discovery import DiscoveryEntry
from app.utils import login_required, show_ban_message


@bp.route('/discovery/<int:entry_id>/resolve', methods=['POST'])
@login_required
def discovery_resolve(entry_id):
    """Fetch a directory entry's actor (find_actor_or_create, with its usual guards) and open its page here, where the
    ordinary Join or Follow button is. This is the first time anything is fetched from it, so a banned user is refused,
    and so is a host banned since the last refresh."""
    if current_user.banned:
        return show_ban_message()
    entry = db.session.get(DiscoveryEntry, entry_id)
    if entry is None:
        abort(404)
    if host_is_excluded(entry.host, frozenset()):
        flash(_('%(name)s is on an instance this site does not federate with.', name=entry.name), 'warning')
        return _back_to_search(entry)
    known = entry.kind == KIND_COMMUNITY and \
        db.session.query(Community.id).filter(Community.ap_profile_id == entry.actor_url.lower()).first() is not None
    actor = find_actor_or_create(entry.actor_url, community_only=entry.kind == KIND_COMMUNITY)
    if isinstance(actor, Community):
        if not known:
            queue_backfill(actor.id)
        return redirect(url_for('activitypub.community_profile', actor=actor.link()))
    if isinstance(actor, User):
        return redirect(url_for('activitypub.user_profile', actor=actor.link()))
    flash(_('%(name)s could not be reached. Please try again later.', name=entry.name), 'warning')
    return _back_to_search(entry)


def _back_to_search(entry):
    """The search the viewer came from, with their search text (the form's `q`) and, for people, the instance whose
    page it was (the form's `instance_domain`, taken only when it is a plain hostname) kept."""
    q = (request.form.get('q') or '').strip() or None
    if entry.kind == KIND_COMMUNITY:
        return redirect(url_for('main.list_communities', search=q))
    instance_domain = request.form.get('instance_domain')
    return redirect(url_for('instance.instance_people',
                            instance_domain=instance_domain if is_hostname(instance_domain) else 'all', q=q))


bp.app_template_global('podcast_byline')(podcast_byline)
bp.app_template_global('backfill_in_progress')(backfill_in_progress)
bp.app_template_global('community_platform')(platform_of)   # 'peertube', 'castopod' or None, for the list badge


@bp.route('/discovery/video/resolve', methods=['POST'])
@login_required
def discovery_video_resolve():
    """Open a wider-network search result here: fetch the video through the authenticated resolve path and go to its
    post. The url came from the viewer's form, so it gets the same check as a search result's. One on our own domains
    opens the local post and is never fetched; a banned user is refused."""
    if current_user.banned:
        return show_ban_message()
    q = (request.form.get('q') or '').strip() or None
    cleaned = clean_video_url((request.form.get('url') or '').strip())
    if cleaned is None:
        abort(400)
    url, host = cleaned
    back = redirect(url_for('search.run_search', q=q, external='1'))
    if is_hosted_uri(url):
        post = hosted_post_for_viewer(url)
        if post is None:
            flash(_('That video was not found.'), 'warning')
            return back
        return redirect(url_for('activitypub.post_ap', post_id=post.id))
    if host_is_excluded(host, frozenset()):
        flash(_('That video is on an instance this site does not federate with.'), 'warning')
        return back
    post = resolve_remote_post_from_search(url)
    if post is None:
        flash(_("Couldn't reach that server. Please try again later."), 'warning')
        return back
    return redirect(url_for('activitypub.post_ap', post_id=post.id))
