"""Scheduled statuses (Mastodon's `scheduled_at`): PieFed's scheduled posts, which the scheduler publishes (app.cli
publish_scheduled_posts). A scheduled status's id is the post's own row id. Listing, rescheduling and cancelling reach
only the person's own unpublished posts.

As in Mastodon, one sooner than five minutes ahead is refused. PieFed schedules posts, not comments or chat messages:
a reply or a direct status with `scheduled_at` is refused.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import g, jsonify, request

from app.extensions import db
from app.api.alpha.utils.post import put_post
from app.constants import POST_STATUS_SCHEDULED, SRC_API
from app.mastodon import bp
from app.mastodon.entities import timestamp
from app.mastodon.errors import failure
from app.mastodon.keyed import Kept, page
from app.mastodon.statuses import VISIBILITY, _attachments
from app.models import Post, utcnow
from app.oauth_server.protect import require_oauth
from app.shared import post as shared_post
from app.utils import Authorised

LEAD = timedelta(minutes=5)  # Mastodon's least time ahead
_PG_INT_MAX = 2 ** 31 - 1


class TooSoon(ValueError):
    """A `scheduled_at` refused; its text is Mastodon's reason."""


def scheduled_at(value) -> datetime | None:
    """`scheduled_at` as a naive UTC datetime, None when it is not given; TooSoon (with Mastodon's reason) for a value
    that is no time with its zone, or one less than five minutes ahead."""
    if value in (None, ''):
        return None
    try:
        when = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        raise TooSoon('Validation failed: Scheduled at is not a time') from None
    if when.tzinfo is None:
        raise TooSoon('Validation failed: Scheduled at needs its time zone')
    when = when.astimezone(timezone.utc).replace(tzinfo=None)
    if when < utcnow() + LEAD:
        raise TooSoon('Validation failed: Scheduled at The scheduled date must be at least 5 minutes in the future')
    return when


def _utc(post: Post) -> datetime:
    """The instant `post` is due, its scheduled_for being a wall-clock time in its own timezone."""
    zone = ZoneInfo(post.timezone or 'UTC')
    return post.scheduled_for.replace(tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)


def scheduled_entity(post: Post) -> dict:
    """Mastodon's ScheduledStatus."""
    media = _attachments(post)
    return {'id': str(post.id), 'scheduled_at': timestamp(_utc(post)),
            'params': {'text': post.body or '', 'poll': None, 'media_ids': [item['id'] for item in media] or None,
                       'sensitive': bool(post.nsfw), 'spoiler_text': post.content_warning or None,
                       'visibility': VISIBILITY.get(post.visibility, 'public'), 'idempotency': None,
                       'scheduled_at': None, 'application_id': None, 'in_reply_to_id': None,
                       'language': post.language_code() if post.language_id else None, 'with_rate_limit': False},
            'media_attachments': media}


def _mine():
    """The person's own scheduled posts, not yet published."""
    return Post.query.filter(Post.user_id == g.oauth_user.id, Post.status == POST_STATUS_SCHEDULED,
                             Post.deleted.is_(False), Post.scheduled_for.is_not(None))


def _own(scheduled_id: int) -> Post | None:
    """One of them, or None."""
    return _mine().filter(Post.id == scheduled_id).first() if scheduled_id <= _PG_INT_MAX else None


def _not_found():
    """Mastodon's 404 answer."""
    return jsonify({'error': 'Record not found'}), 404


@bp.route('/api/v1/scheduled_statuses')
@require_oauth('read:statuses')
def scheduled_statuses():
    """The person's scheduled statuses."""
    query = _mine().with_entities(Post, Post.created_at, Post.id)
    posts, link = page([Kept(query, Post.created_at, Post.id)], request.args)
    response = jsonify([scheduled_entity(post) for post in posts])
    if link is not None:
        response.headers['Link'] = link
    return response


@bp.route('/api/v1/scheduled_statuses/<int:scheduled_id>')
@require_oauth('read:statuses')
def scheduled_status(scheduled_id):
    """One scheduled status."""
    post = _own(scheduled_id)
    return jsonify(scheduled_entity(post)) if post is not None else _not_found()


@bp.route('/api/v1/scheduled_statuses/<int:scheduled_id>', methods=['PUT'])
@require_oauth('write:statuses')
def reschedule(scheduled_id):
    """A new time, through the alpha API's edit, which keeps everything else of the post; it reads the time in its
    author's timezone, so the instant asked for is given in that zone."""
    post = _own(scheduled_id)
    if post is None:
        return _not_found()
    body = request.get_json(silent=True) if request.is_json else request.form
    value = body.get('scheduled_at') if isinstance(body, dict) or body is request.form else None
    try:
        when = scheduled_at(value)
    except TooSoon as refusal:
        return jsonify({'error': str(refusal)}), 422
    if when is None:
        return jsonify({'error': 'Validation failed: Scheduled at must be given'}), 422
    wall = when.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(g.oauth_user.timezone or 'UTC')).replace(tzinfo=None)
    try:
        put_post(Authorised(g.oauth_user), {'post_id': post.id, 'scheduled_for': wall})
    except Exception as error:
        return failure(error)
    db.session.expire_all()
    return jsonify(scheduled_entity(db.session.get(Post, post.id)))


@bp.route('/api/v1/scheduled_statuses/<int:scheduled_id>', methods=['DELETE'])
@require_oauth('write:statuses')
def cancel_scheduled(scheduled_id):
    """Deletes a scheduled status before it is published."""
    post = _own(scheduled_id)
    if post is None:
        return _not_found()
    try:
        shared_post.delete_post(post.id, True, SRC_API, Authorised(g.oauth_user))
    except Exception as error:
        return failure(error)
    return jsonify({})
