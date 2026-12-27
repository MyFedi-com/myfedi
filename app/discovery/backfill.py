"""Fills a community that discovery created, which find_actor_or_create leaves empty, with the backfill that adding a
community by name uses: moderators, then up to 50 outbox items. The sync polls the communities it follows through it
too, stopping at the first post already here."""
from flask import current_app

from app.extensions import cache, celery, db
from app.activitypub.fetch import remote_object_to_json
from app.community.backfill import retrieve_mods_and_backfill
from app.models import Community


# the in-progress flag expires on its own, so a lost task cannot leave the hint up for good
IN_PROGRESS_SECONDS = 600


def _in_progress_key(community_id: int) -> str:
    """The cache key of a community's in-progress flag."""
    return f'discovery:backfilling:{community_id}'


def backfill_in_progress(community_id) -> bool:
    """Whether a backfill is queued or running, for the empty community page's hint that posts are on the way."""
    return bool(community_id) and cache.get(_in_progress_key(community_id)) is not None


def run_backfill(community_id: int, stop_at_known: bool = False):
    """Moderators, then the outbox, as a first backfill does; with stop_at_known (a proactive sync poll) the walk ends
    at the first post already stored. Returns retrieve_mods_and_backfill's outcome, None for a missing community or
    a local one, whose posts are here already."""
    community = db.session.get(Community, community_id)
    if community is None or not community.ap_profile_id or community.is_local():
        return None
    # A PeerTube channel's moderators come only from its actor document, and its videos are attributed to them: without
    # it the backfill skips every video.
    community_json = remote_object_to_json(community.ap_profile_id)
    return retrieve_mods_and_backfill(community.id, community.ap_domain, community.name,
                                      community_json if isinstance(community_json, dict) else None,
                                      stop_at_known=stop_at_known)


@celery.task
def backfill_discovered_community(community_id: int):
    """Task for run_backfill that clears the in-progress flag however the backfill ends."""
    try:
        run_backfill(community_id)
    finally:
        cache.delete(_in_progress_key(community_id))


def queue_backfill(community_id: int) -> None:
    """Set the in-progress flag and queue the first backfill (run at once in debug mode)."""
    cache.set(_in_progress_key(community_id), 1, timeout=IN_PROGRESS_SECONDS)
    if current_app.debug:
        backfill_discovered_community(community_id)
    else:
        backfill_discovered_community.delay(community_id)
