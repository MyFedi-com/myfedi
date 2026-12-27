"""Proactive sync of PeerTube channels and Castopod podcasts
(docs/superpowers/specs/2026-10-05-proactive-discovery-sync-design.md). Each remote host's top N directory entries are
followed by the instance actor and polled daily; the rest are left alone."""

from datetime import timedelta

from flask import current_app
from sqlalchemy import func

from app.extensions import celery, db
from app.activitypub.util import find_actor_or_create
from app.activitypub.fetch import remote_object_to_json
from app.discovery import ADDS_PER_HOST_PER_RUN, ADDS_PER_RUN, KIND_COMMUNITY, MAX_PER_HOST, POLL_SPACING_SECONDS, \
    UNRESOLVED_RETRY_DAYS, UNRESOLVED_RETRY_SLOTS
from app.discovery.backfill import backfill_in_progress, queue_backfill, run_backfill
from app.discovery.filters import host_is_excluded
from app.discovery.instance_actor import needs_refollow, send_instance_follow, send_instance_undo
from app.discovery.people import enqueue_person_polls, reconcile_people
from app.models import Community, utcnow
from app.tables.discovery import DiscoveryEntry, DiscoveryExclusion, DiscoverySync
from app.storefront import acting_as_primary, is_hosted_uri
from app.utils import get_setting

SYNC_PLATFORMS = ('peertube', 'castopod')


def sync_per_host() -> int:
    """discovery_sync_per_host, or 0 for anything that is not an int from 0 to MAX_PER_HOST (bools included)."""
    value = get_setting('discovery_sync_per_host', 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return min(value, MAX_PER_HOST)


def sync_platforms() -> list:
    """The platforms the admin chose to sync, unknown ones dropped; none when the setting is no list."""
    value = get_setting('discovery_sync_platforms', list(SYNC_PLATFORMS))
    if not isinstance(value, list):
        return []
    return [platform for platform in SYNC_PLATFORMS if platform in value]


def _unusable_community_urls() -> set:
    """ap_profile_ids of communities an admin banned or the remote deleted: never synced, never counted."""
    rows = db.session.query(Community.ap_profile_id).filter(
        (Community.banned == True) | (Community.ap_deleted_at != None), Community.ap_profile_id != None)
    return {url for (url,) in rows}


def _excluded_urls() -> set:
    """Actor URLs of communities an admin deleted: never synced again."""
    return {url for (url,) in db.session.query(DiscoveryExclusion.actor_url)}


def forget_synced_community(community) -> None:
    """Call before an admin deletes a community: unfollow it if it is synced and remember its URLs, so the next
    reconcile does not re-create and re-follow it. The delete cascades the sync row."""
    row = db.session.get(DiscoverySync, community.id)
    if row is not None:
        send_instance_undo(row, community)
    if community.ap_profile_id and not community.is_local():
        urls = {community.ap_profile_id.lower()}
        if row is not None:
            urls.add(row.follow_target.lower())
        known = {url for (url,) in db.session.query(DiscoveryExclusion.actor_url)
                 .filter(DiscoveryExclusion.actor_url.in_(urls))}
        for url in urls - known:
            db.session.add(DiscoveryExclusion(actor_url=url))
    db.session.commit()


def desired_entries() -> dict:
    """{host: [DiscoveryEntry, ...]}: each host's top sync_per_host() communities by followers. Not NSFW, on no blocked
    host, and not banned, remotely deleted or removed by an admin here."""
    per_host, platforms = sync_per_host(), sync_platforms()
    if per_host == 0 or not platforms:
        return {}
    unusable = _unusable_community_urls()
    deleted = _excluded_urls()
    query = db.session.query(DiscoveryEntry).filter(DiscoveryEntry.kind == KIND_COMMUNITY,
                                                    DiscoveryEntry.platform.in_(platforms),
                                                    DiscoveryEntry.nsfw == False) \
        .order_by(func.lower(DiscoveryEntry.host), DiscoveryEntry.followers.desc(), DiscoveryEntry.name,
                  DiscoveryEntry.id)
    desired, excluded = {}, {}
    for entry in query:
        host = entry.host.lower()
        if host not in excluded:
            excluded[host] = host_is_excluded(host, frozenset())
        if excluded[host] or entry.actor_url.lower() in unusable or entry.actor_url.lower() in deleted:
            continue
        chosen = desired.setdefault(host, [])
        if len(chosen) < per_host:
            chosen.append(entry)
    return {host: entries for host, entries in desired.items() if entries}


ERROR_LIMIT = 255   # the length of discovery_sync.last_error


def _unusable(community) -> bool:
    """Whether the community is missing, banned here or deleted by its server, so never synced."""
    return community is None or community.banned or community.ap_deleted_at is not None


@celery.task
@acting_as_primary()
def poll_synced_community(community_id: int) -> None:
    """Re-walk one synced outbox, newest first, up to the first post already here. Failures are recorded on the row and
    left for tomorrow's run: no retry here. Runs as the primary domain, whoever queued it."""
    row = db.session.get(DiscoverySync, community_id)
    if row is None:
        return
    if _unusable(db.session.get(Community, community_id)):
        drop_row(row)
        return
    try:
        outcome = run_backfill(community_id, stop_at_known=True)
    except Exception as error:
        current_app.logger.info(f'discovery sync: poll of community {community_id} failed: {type(error).__name__}')
        db.session.rollback()
        outcome = f'{type(error).__name__}: {error}'
    row = db.session.get(DiscoverySync, community_id)   # again: a reconcile may have dropped it mid-poll
    if row is None:
        return
    row.last_polled_at = utcnow()
    row.last_error = outcome[:ERROR_LIMIT] if outcome else None
    db.session.commit()




def _host(url: str) -> str:
    """The host of a stored actor URL, lower-cased, to space polls by."""
    return url.split('/')[2].lower() if url.count('/') >= 2 else ''


def drop_row(row) -> None:
    """Unfollow and forget a synced community. The community and its posts stay."""
    community = db.session.get(Community, row.community_id)
    if community is not None:
        send_instance_undo(row, community)
    db.session.delete(row)
    db.session.commit()


def _exclude_alias(entry) -> None:
    """Exclude this entry's URL too: it is another name for a community an admin deleted."""
    if db.session.get(DiscoveryExclusion, entry.actor_url.lower()) is None:
        db.session.add(DiscoveryExclusion(actor_url=entry.actor_url.lower()))
    db.session.commit()


def _unresolved(entry, why: str) -> bool:
    """Log why an entry did not resolve and stamp it, so that it is not fetched again until _retry_due. Returns False,
    for _add."""
    current_app.logger.info(f'discovery sync: {entry.actor_url} {why}')
    entry.unresolved_at = utcnow()
    db.session.commit()
    return False


def _add(entry, held) -> bool:
    """Resolve a directory entry to a community, sync it and follow it; False when it is not added. One of our own
    communities is neither fetched nor followed, and one an admin deleted never comes back, by whatever URL it is
    listed."""
    if is_hosted_uri(entry.actor_url):
        return False
    community = db.session.query(Community).filter(Community.ap_profile_id == entry.actor_url.lower()).first()
    if community is None:
        # The canonical id is read before any lookup can re-create the community an admin deleted.
        document = remote_object_to_json(entry.actor_url)
        if not isinstance(document, dict):
            # find_actor_or_create would only fetch the same dead URL again
            return _unresolved(entry, 'could not be fetched')
        canonical = document.get('id')
        if isinstance(canonical, str) and db.session.get(DiscoveryExclusion, canonical.lower()) is not None:
            _exclude_alias(entry)
            return False
        community = find_actor_or_create(entry.actor_url, community_only=True)
        if not isinstance(community, Community):
            return _unresolved(entry, 'did not resolve to a community')
    if _unusable(community):   # reached by an alias URL, which desired_entries could not match
        return False
    # The remote may have answered find_actor_or_create with another id than the pre-check saw, so the stored one is
    # checked too. Building from the pre-fetched document instead would skip find_actor_or_create's Castopod twin
    # handling.
    if community.ap_profile_id and db.session.get(DiscoveryExclusion, community.ap_profile_id.lower()) is not None:
        _exclude_alias(entry)
        return False
    if db.session.get(DiscoverySync, community.id) is not None:
        return False
    if not community.post_count:
        queue_backfill(community.id)
    row = DiscoverySync(community_id=community.id, entry_id=entry.id, follow_target=entry.actor_url)
    entry.unresolved_at = None
    db.session.add(row)
    db.session.commit()
    held[row.follow_target.lower()] = row
    send_instance_follow(row, community)
    return True


def _retry_due(entry, now, retry_after) -> bool:
    """An unresolved entry is fetched again once UNRESOLVED_RETRY_DAYS have passed, on its own night of the week."""
    on_its_night = entry.id % UNRESOLVED_RETRY_SLOTS == now.toordinal() % UNRESOLVED_RETRY_SLOTS
    return entry.unresolved_at <= retry_after and on_its_night


def reconcile_sync() -> dict:
    """Keep exactly the desired communities followed: drop the rest, re-send unanswered Follows and add new ones,
    bounded per host and per run. A failing host does not stop the others. Returns the counts and the failed hosts."""
    desired = desired_entries()
    wanted = {entry.actor_url.lower() for entries in desired.values() for entry in entries}
    summary = {'added': 0, 'dropped': 0, 'refollowed': 0, 'failed_hosts': []}
    held = {}
    for row in db.session.query(DiscoverySync).all():
        community = db.session.get(Community, row.community_id)
        if _unusable(community) or row.follow_target.lower() not in wanted:
            try:
                drop_row(row)
                summary['dropped'] += 1
            except Exception:
                current_app.logger.exception(f'discovery sync: dropping community {row.community_id} failed')
                db.session.rollback()
        else:
            held[row.follow_target.lower()] = row
    now = utcnow()
    retry_after = now - timedelta(days=UNRESOLVED_RETRY_DAYS)
    run_added = 0   # adds commit one by one, so they count even when their host later fails
    for host in sorted(desired):
        try:
            added = 0
            for entry in desired[host]:
                row = held.get(entry.actor_url.lower())
                if row is not None:
                    if needs_refollow(row, now):
                        if send_instance_follow(row, db.session.get(Community, row.community_id)):
                            summary['refollowed'] += 1
                elif entry.unresolved_at is not None and not _retry_due(entry, now, retry_after):
                    continue
                elif added < ADDS_PER_HOST_PER_RUN and run_added < ADDS_PER_RUN and _add(entry, held):
                    added += 1
                    run_added += 1
            summary['added'] += added
        except Exception:
            current_app.logger.exception(f'discovery sync: reconcile of {host} failed')
            db.session.rollback()
            summary['failed_hosts'].append(host)
    return summary


def enqueue_polls() -> int:
    """One poll per synced community; one host sees at most one poll every POLL_SPACING_SECONDS."""
    per_host = {}
    queued = 0
    for row in db.session.query(DiscoverySync).order_by(DiscoverySync.community_id).all():
        if backfill_in_progress(row.community_id):
            continue
        slot = per_host.get(_host(row.follow_target), 0)
        per_host[_host(row.follow_target)] = slot + 1
        if current_app.debug:
            poll_synced_community(row.community_id)
        else:
            poll_synced_community.apply_async(args=[row.community_id], countdown=slot * POLL_SPACING_SECONDS)
        queued += 1
    return queued


@celery.task
@acting_as_primary()
def reconcile_sync_task() -> dict:
    """The whole sync for the admin's button: channels and podcasts, then Pixelfed people, and their polls. Runs as the
    primary domain, whoever queued it."""
    summary = reconcile_sync()
    enqueue_polls()
    summary['people'] = reconcile_people()
    enqueue_person_polls()
    return summary
