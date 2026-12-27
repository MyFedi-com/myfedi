"""Mastodon's notifications (v1). PieFed's that have a Mastodon form:

- a new post by a person or community the viewer follows, or in a topic or feed they watch: `status`;
- a comment under a post or comment they are subscribed to, and a mention of them: `mention`, with the reply or
  mentioning status;
- a chat message to them: `mention`, with the message as a direct status (app.mastodon.chats);
- a new follower: `follow`; a follow request: `follow_request`.

The rest are not listed, nor is one about something the viewer may no longer read. Pages are cut by notification id
(`max_id`, `since_id`, `min_id`) and named in a Link header. PieFed reports Mastodon 4.3 and API level 2, so an app
may ask for app.mastodon.grouped instead.
"""
from flask import g, jsonify, request

from app.extensions import db
from app.constants import NOTIF_FOLLOW, NOTIF_FOLLOW_REQUEST, NOTIF_MENTION, NOTIF_MESSAGE
from app.hidden_routes import hidden_notifications
from app.mastodon import bp
from app.mastodon.chats import chat_status, find_chat, readable_chat
from app.mastodon.entities import timestamp
from app.mastodon.kinds import COMMENT_TYPES, POST_TYPES, TYPES
from app.mastodon.paging import DEFAULT_LIMIT, MAX_LIMIT, links
from app.mastodon.statuses import Page
from app.mastodon.timelines import readable
from app.models import ChatMessage, Notification, Post, PostReply, User
from app.oauth_server.protect import require_oauth
from app.shared import user as shared_user

_PG_INT_MAX = 2 ** 31 - 1


def _int(name: str) -> int | None:
    """A notification id of the query, or None for a missing or impossible one."""
    value = request.args.get(name, '')
    return int(value) if value.isdigit() and 0 < int(value) <= _PG_INT_MAX else None


def _limit() -> int:
    """The page size asked for, from 1 to MAX_LIMIT."""
    value = request.args.get('limit', '')
    return min(max(int(value), 1), MAX_LIMIT) if value.isdigit() else DEFAULT_LIMIT


def _kinds() -> list[int]:
    """The PieFed types the request's `types[]` and `exclude_types[]` leave."""
    wanted = set(request.args.getlist('types[]') or request.args.getlist('types')) or set(TYPES.values())
    unwanted = set(request.args.getlist('exclude_types[]') or request.args.getlist('exclude_types'))
    return [kind for kind, name in TYPES.items() if name in wanted and name not in unwanted]


def _subject(notification: Notification):
    """The post or comment a notification is about, or None (a follow has none)."""
    targets = notification.targets or {}
    if notification.notif_type == NOTIF_MESSAGE:
        return find_chat(targets.get('message_id'))
    if notification.notif_type in POST_TYPES or (notification.notif_type == NOTIF_MENTION and
                                                  notification.subtype == 'post_mention'):
        return db.session.get(Post, targets.get('post_id') or 0)
    if notification.notif_type in COMMENT_TYPES or notification.notif_type == NOTIF_MENTION:
        return db.session.get(PostReply, targets.get('comment_id') or 0)
    return None


def shown(rows: list[Notification], viewer_id: int) -> list[tuple]:
    """(notification, author, subject) for each one the viewer may be told of, on this request's domain: not hidden
    here, its author there and not muted with their notifications, and what it is about still readable. The one
    gate for the notifications list and Web Push (app.push_delivery), which asks it on each token's own domain."""
    muted = set(shared_user.muted_ids(viewer_id, notifications_only=True))
    told = []
    for notification, hidden in zip(rows, hidden_notifications(rows)):
        author = db.session.get(User, notification.author_id) if notification.author_id else None
        if notification.notif_type not in TYPES:  # a kind with no Mastodon form has no subject to read
            if not hidden and (author is None or author.id not in muted):
                told.append((notification, author, None))
            continue
        if hidden or author is None or author.deleted or author.id in muted:
            continue
        subject = _subject(notification)
        may_read = readable_chat if notification.notif_type == NOTIF_MESSAGE else readable
        if notification.notif_type not in (NOTIF_FOLLOW, NOTIF_FOLLOW_REQUEST) and not may_read(subject, viewer_id):
            continue
        told.append((notification, author, subject))
    return told


def entity(notification: Notification, author: User, subject, page: Page) -> dict:
    """Mastodon's Notification of one that `shown` told; `page` holds the statuses and authors of the whole answer."""
    entity = {'id': str(notification.id), 'type': TYPES[notification.notif_type],
              'created_at': timestamp(notification.created_at), 'group_key': f'ungrouped-{notification.id}',
              'account': page.account(author)}
    if isinstance(subject, ChatMessage):
        entity['status'] = chat_status(subject, page.viewer_id)
    elif subject is not None:
        entity['status'] = page.statuses([subject])[0]
    return entity


def page_rows() -> list[Notification]:
    """The viewer's notifications of the kinds asked for, one page as `max_id`, `since_id`, `min_id` and `limit` cut
    it, newest first: the rows read, before `shown` leaves any out."""
    query = Notification.query.filter(Notification.user_id == g.oauth_user.id, Notification.notif_type.in_(_kinds()))
    if muted := shared_user.muted_ids(g.oauth_user.id, notifications_only=True):
        query = query.filter(Notification.author_id.not_in(muted))
    if (max_id := _int('max_id')) is not None:
        query = query.filter(Notification.id < max_id)
    if (since_id := _int('since_id')) is not None:
        query = query.filter(Notification.id > since_id)
    ascending = (min_id := _int('min_id')) is not None
    if ascending:
        query = query.filter(Notification.id > min_id)
    order = Notification.id.asc() if ascending else Notification.id.desc()
    rows = query.order_by(order).limit(_limit()).all()
    if ascending:
        rows.reverse()
    return rows


def told_page(told: list[tuple]) -> Page:
    """One Page for the statuses and authors of the notifications `told`."""
    page = Page(g.oauth_user, [subject for _n, _a, subject in told if isinstance(subject, (Post, PostReply))])
    page.authors.update({author.id: author for _n, author, _s in told})
    return page


@bp.route('/api/v1/notifications')
@require_oauth('read:notifications')
def notifications():
    """The person's notifications, a page at a time."""
    rows = page_rows()
    told = shown(rows, g.oauth_user.id)
    page = told_page(told)
    response = jsonify([entity(notification, author, subject, page) for notification, author, subject in told])
    if rows:  # the rows read, not only those shown: a page of hidden ones still leads on
        response.headers['Link'] = links(str(rows[0].id), str(rows[-1].id))
    return response


def own_shown(notification_id: int) -> tuple | None:
    """(notification, author, subject) of the viewer's own notification `notification_id`, when it has a Mastodon form
    and they may be told of it; None otherwise, one answer for anyone else's and for none."""
    if notification_id > _PG_INT_MAX:
        return None
    notification = db.session.get(Notification, notification_id)
    if notification is None or notification.user_id != g.oauth_user.id or notification.notif_type not in TYPES:
        return None
    told = shown([notification], g.oauth_user.id)
    return told[0] if told else None


def _not_found():
    """Mastodon's 404 answer."""
    return jsonify({'error': 'Record not found'}), 404


@bp.route('/api/v1/notifications/<int:notification_id>')
@require_oauth('read:notifications')
def one_notification(notification_id):
    """One notification."""
    if (told := own_shown(notification_id)) is None:
        return _not_found()
    return jsonify(entity(*told, told_page([told])))


def dismiss(notification_id: int):
    """Mastodon's dismiss deletes the notification, as the web's delete does (app.shared.user.delete_notifications)."""
    if (told := own_shown(notification_id)) is None:
        return _not_found()
    shared_user.delete_notifications(g.oauth_user, [told[0]])
    return jsonify({})


@bp.route('/api/v1/notifications/<int:notification_id>/dismiss', methods=['POST'])
@require_oauth('write:notifications')
def dismiss_notification(notification_id):
    """Dismisses one notification."""
    return dismiss(notification_id)


@bp.route('/api/v1/notifications/clear', methods=['POST'])
@require_oauth('write:notifications')
def clear_notifications():
    """Every notification an app is shown (the kinds with a Mastodon form), deleted; the others (a ban, a report, a
    moderator's action), which no app lists, stay for the web's page."""
    mine = Notification.query.filter(Notification.user_id == g.oauth_user.id,
                                     Notification.notif_type.in_(list(TYPES))).all()
    shared_user.delete_notifications(g.oauth_user, mine)
    return jsonify({})


UNREAD_LIMIT, UNREAD_MOST = 100, 1000


def unread_count():
    """How many of the notifications an app would be shown are unread (PieFed's own read mark: it keeps no Mastodon
    marker), counted to `limit` (100, at most 1000), as Mastodon caps its count."""
    value = request.args.get('limit', '')
    cap = min(max(int(value), 1), UNREAD_MOST) if value.isdigit() else UNREAD_LIMIT
    query = Notification.query.filter(Notification.user_id == g.oauth_user.id, Notification.read.is_(False),
                                      Notification.notif_type.in_(_kinds()))
    if muted := shared_user.muted_ids(g.oauth_user.id, notifications_only=True):
        query = query.filter(Notification.author_id.not_in(muted))
    rows = query.order_by(Notification.id.desc()).limit(cap).all()
    return jsonify({'count': len(shown(rows, g.oauth_user.id))})


@bp.route('/api/v1/notifications/unread_count')
@require_oauth('read:notifications')
def unread_count_v1():
    """The unread count."""
    return unread_count()
