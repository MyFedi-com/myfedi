"""The instance actor (/actor) as the follower of proactively synced channels, podcasts and Pixelfed people. A Follow
from /actor puts no user in a community: its Accept or Reject changes only the sync row."""
import uuid
from datetime import timedelta

from flask import current_app

from app.extensions import db
from app.activitypub.signature import send_post_request
from app.discovery import FOLLOW_RETRY_DAYS, SYNC_FAILED, SYNC_NONE, SYNC_PENDING
from app.discovery.instance_answers import instance_actor_url
from app.federation_urls import activity_id, instance_actor_signing
from app.models import utcnow
from app.storefront import primary_domain


def _signing():
    """The primary domain's instance actor key (Site row 1's) and keyId; MissingInstanceKey when it has none, before
    anything is sent or the row changes. The sync belongs to the primary domain."""
    return instance_actor_signing(primary_domain())


def follow_activity(row) -> dict:
    """The Follow a sync row stands for, with the same id every time, so that an Undo or a re-send names the first."""
    return {'actor': instance_actor_url(), 'to': [row.follow_target], 'object': row.follow_target, 'type': 'Follow',
            'id': activity_id('follow', primary_domain(), row.follow_uuid)}


def send_instance_follow(row, community) -> bool:
    """Send (or re-send, under the same uuid) the instance actor's Follow. An offline or inbox-less peer gets
    nothing and the row stays 'none', which the next reconcile retries."""
    instance = community.instance
    if instance is None or not instance.online() or not community.ap_inbox_url:
        row.follow_state = SYNC_NONE
        db.session.commit()
        return False
    if not row.follow_uuid:
        row.follow_uuid = str(uuid.uuid4())
    private_key, key_id = _signing()
    send_post_request(community.ap_inbox_url, follow_activity(row), private_key, key_id, timeout=10)
    row.follow_state = SYNC_PENDING
    row.followed_at = utcnow()
    db.session.commit()
    return True


def send_instance_undo(row, community) -> None:
    """Best-effort: a peer that cannot be told still loses the row, so a dead host never pins it."""
    if not row.follow_uuid or not community.ap_inbox_url:
        return
    try:
        undo = {'type': 'Undo', 'actor': instance_actor_url(), 'object': follow_activity(row),
                'id': activity_id('undo', primary_domain(), str(uuid.uuid4()))}
        private_key, key_id = _signing()
        send_post_request(community.ap_inbox_url, undo, private_key, key_id, timeout=10)
    except Exception as error:
        current_app.logger.info(f'discovery sync: undo to {community.ap_inbox_url} failed: {type(error).__name__}')


def needs_refollow(row, now) -> bool:
    """Whether a sync row's Follow goes out again: never sent, or unanswered or refused delivery for a week. A row
    of either table, a channel's or a person's."""
    if row.follow_state == SYNC_NONE:
        return True
    return row.follow_state in (SYNC_PENDING, SYNC_FAILED) and (row.followed_at is None
                                                 or row.followed_at < now - timedelta(days=FOLLOW_RETRY_DAYS))
