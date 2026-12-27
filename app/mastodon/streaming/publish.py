"""What the streaming server is told (spec §9.2): each event by id alone, once the transaction that made it commits,
on the Redis channel CHANNEL, and only while streaming is on (STREAMING_URL). Who may see it is asked by the streaming
server, per viewer.

- A post is told when it is published (`post_published`, called by app.connections.dispatch) or comes in
  (`_post_stored`, through `post_stored_hooks`; a backfill is not new).
- A comment, an edit, a deletion, a notification an app is shown and a chat message are seen by the session itself
  (`after_flush`), whatever path made them, and told after the commit; a rollback forgets them.
"""
import json

from flask import current_app, has_app_context
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from app import utils
from app.mastodon.ids import status_id
from app.mastodon.kinds import TYPES
from app.models import ChatMessage, Notification, Post, PostReply, post_stored_hooks

CHANNEL = 'mastodon_streaming'
_PENDING = 'mastodon_streaming_events'


def enabled() -> bool:
    return has_app_context() and bool(current_app.config.get('STREAMING_URL'))


def send(events: list[dict]) -> None:
    """Publish `events`, in order. A Redis failure is logged: what was committed stays committed."""
    if not events or not enabled():
        return
    try:
        pipe = utils.get_redis_connection().pipeline()
        for item in events:
            pipe.publish(CHANNEL, json.dumps(item, separators=(',', ':')))
        pipe.execute()
    except Exception as error:
        current_app.logger.warning('Mastodon streaming events not published: %s', error)


def _status(row) -> dict:
    return {'event': 'status', 'kind': 'reply' if isinstance(row, PostReply) else 'post', 'id': row.id}


def post_published(post: Post) -> None:
    """A local post went out (made, or its schedule, draft or media processing ended): committed by the caller."""
    send([_status(post)])


def _post_stored(post: Post, community, backfill: bool) -> None:
    if not backfill:
        send([_status(post)])


post_stored_hooks.append(_post_stored)


def _turned_true(row, name: str) -> bool:
    history = inspect(row).attrs[name].history
    return bool(history.added) and bool(history.added[0]) and not (history.deleted and history.deleted[0])


def _changed(row, name: str) -> bool:
    return bool(inspect(row).attrs[name].history.added)


def _events_of(session) -> list[dict]:
    events = []
    for row in session.new:
        if isinstance(row, PostReply):
            events.append(_status(row))
        elif isinstance(row, Notification) and row.notif_type in TYPES:
            events.append({'event': 'notification', 'user_id': row.user_id, 'id': row.id})
        elif isinstance(row, ChatMessage):
            events.append({'event': 'chat', 'id': row.id})
    for row in session.dirty:
        if not isinstance(row, (Post, PostReply)):
            continue
        if _turned_true(row, 'deleted'):
            events.append({'event': 'delete', 'status_id': status_id(row)})
        elif _changed(row, 'edited_at') and not row.deleted:
            events.append({'event': 'edit', 'kind': _status(row)['kind'], 'id': row.id})
    for row in session.deleted:
        if isinstance(row, (Post, PostReply)):
            events.append({'event': 'delete', 'status_id': status_id(row)})
    return events


@event.listens_for(Session, 'after_flush')
def _note(session, flush_context):
    if enabled() and (events := _events_of(session)):
        session.info.setdefault(_PENDING, []).extend(events)


@event.listens_for(Session, 'after_commit')
def _send_after_commit(session):
    """The outermost commit only: a savepoint's release is not the commit (as app.utils' unread-count events)."""
    if session.in_nested_transaction():
        return
    send(session.info.pop(_PENDING, []))


@event.listens_for(Session, 'after_soft_rollback')
def _forget(session, previous_transaction):
    if previous_transaction.parent is None:
        session.info.pop(_PENDING, None)
