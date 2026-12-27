"""A person's notifications and private messages in Lemmy 1.0's API, which lists both as one. They are PieFed's own
notifications and the messages the person received, merged newest first; an entry they may no longer see is left out. A
message's notification id is its id negated, so one id names either. Sending, editing, deleting and reporting a message
are alpha's."""
from flask import request

from app.extensions import db, limiter
from app.api.alpha.routes import MESSAGE_LIMIT, MESSAGE_SCOPE
from app.trusted_request import is_trusted_request
from app.api.alpha.schema import CreatePrivateMessageRequest, DeletePrivateMessageRequest, \
    EditPrivateMessageRequest, ReportPrivateMessageRequest
from app.api.alpha.utils.private_message import post_private_message, post_private_message_delete, \
    post_private_message_mark_as_read, post_private_message_report, put_private_message
from app.api.alpha.utils.reply import get_reply
from app.api.alpha.utils.user import post_user_mark_all_as_read, put_user_notification_state
from app.api.alpha.views import post_view, private_message_view
from app.constants import NOTIF_MENTION, NOTIF_POST, NOTIF_REPLY
from app.hidden_routes import hidden_notifications, hidden_unread
from app.lemmy import arguments
from app.lemmy.v4 import bp, paging, shapes
from app.lemmy.v4.answers import answer, success
from app.lemmy.v4.moderation import private_message_report_view
from app.models import ChatMessage, Notification, Post
from app.reads import inbox as reads_inbox
from app.reads import post as reads_post
from app.reads.viewer import Restrictions
from app.utils import authorise_api_user

KINDS = {'all': {'reply', 'mention', 'subscribed', 'private_message'}, 'reply': {'reply'}, 'mention': {'mention'},
         'subscribed': {'subscribed'}, 'private_message': {'private_message'}, 'mod_action': set()}
COMMENTED = (NOTIF_REPLY, NOTIF_POST)
DEFAULT_LIMIT = 20


def _flag(name: str) -> bool:
    """Whether the query sets the flag `name`."""
    return request.args.get(name) == 'true'


def _creator() -> int | None:
    """The query's `creator_id`; None when none is given, invalid_request for one that is no number."""
    given = request.args.get('creator_id') or ''
    if given and not given.isdigit():
        raise Exception('invalid_request')
    return int(given) if given else None


def _comment_data(auth: str, comment_id) -> dict:
    """A notification's comment, as the person may see it; alpha's handler raises when they may not."""
    return {'type_': 'comment', **shapes.comment_view(get_reply(auth, {'id': comment_id})['comment_view'])}


def _post_data(user_id: int, post_id) -> dict:
    """A notification's post, as the person may see it; raises when it is gone or they may not."""
    post = db.session.get(Post, post_id)
    if post is None or post.deleted:
        raise Exception('not_found')
    reads_post.refuse_unreadable_post(post, user_id, Restrictions(user_id))
    return {'type_': 'post', **shapes.post_view(post_view(post=post, variant=2, user_id=user_id))}


def _notification(row, auth: str, user_id: int) -> dict:
    """NotificationView of one of PieFed's notifications; raises when its comment or post is one the person may not see
    now, or no longer there."""
    targets = row.targets or {}
    kind = reads_inbox.KINDS[row.notif_type]
    if row.notif_type in COMMENTED or (row.notif_type == NOTIF_MENTION and 'comment_id' in targets):
        data = _comment_data(auth, targets['comment_id'])
    else:
        data = _post_data(user_id, targets['post_id'])
    creator = data['creator']['id']
    return {'notification': {'id': row.id, 'recipient_id': user_id, 'read': bool(row.read),
                             'published_at': shapes.v3.timestamp(row.created_at), 'kind': kind,
                             'comment_id': data['comment']['id'] if data['type_'] == 'comment' else None,
                             'post_id': data['post']['id'], 'creator_id': creator},
            'data': data}


def _message(message, user_id: int) -> dict:
    """NotificationView of a private message received. Its id is negated (see the file's header)."""
    data = {'type_': 'private_message', **shapes.private_message_view(private_message_view(message, variant=1))}
    return {'notification': {'id': -message.id, 'recipient_id': user_id, 'read': bool(message.read),
                             'published_at': shapes.v3.timestamp(message.created_at), 'kind': 'private_message',
                             'private_message_id': message.id, 'creator_id': message.sender_id},
            'data': data}


def _cursor_of(row) -> str:
    """The cursor that continues the list after `row`: its place in _order's order."""
    rank = reads_inbox.MESSAGE_RANK if isinstance(row, ChatMessage) else reads_inbox.NOTIFICATION_RANK
    return paging.keyset_cursor(row.created_at, rank, row.id)


def _order(row) -> tuple:
    """The merged list's order: by time, then by kind and id, so entries of the same moment never swap between pages."""
    rank = reads_inbox.MESSAGE_RANK if isinstance(row, ChatMessage) else reads_inbox.NOTIFICATION_RANK
    return row.created_at, rank, row.id


@bp.route('/account/notification/list')
def list_notifications():
    """PagedResponse<NotificationView>: a page of the notifications and the messages received, merged newest first. A
    cursor is the last entry a page answered: each list is read from after it, at most `limit + 1` rows of
    each, however far the person has paged."""
    user_id = authorise_api_user(arguments.auth())
    kinds = KINDS.get(request.args.get('type_') or 'all')
    if kinds is None:
        raise Exception('invalid_request')
    before, limit = paging.keyset(3), paging.limit(DEFAULT_LIMIT)
    unread_only, creator_id = _flag('unread_only'), _creator()
    sources = []
    if kinds - {'private_message'}:
        sources.append(reads_inbox.notifications(user_id, kinds, unread_only, creator_id, before))
    if 'private_message' in kinds:
        sources.append(reads_inbox.received_messages(user_id, unread_only, creator_id, before))
    candidates = sorted((row for source in sources for row in source.limit(limit + 1).all()), key=_order,
                        reverse=True)
    rows = candidates[:limit]
    notified = [row for row in rows if not isinstance(row, ChatMessage)]
    hidden = dict(zip((row.id for row in notified), hidden_notifications(notified)))
    items = []
    for row in rows:
        if isinstance(row, ChatMessage):
            items.append(_message(row, user_id))
        elif not hidden[row.id]:
            try:
                items.append(_notification(row, arguments.auth(), user_id))
            except Exception:   # about a comment or post the person may not see now, or no longer there
                continue
    answered = {'items': items}
    if len(candidates) > limit:
        answered['next_page'] = _cursor_of(rows[-1])
    return answer(answered)


def unread_notification_count(user) -> int:
    """The unread notifications the list lists, less those about something hidden here, and the unread messages
    received."""
    unread = reads_inbox.notifications(user.id, KINDS['all'], True, None)
    counts = {}
    for row in unread.with_entities(Notification.notif_type, Notification.subtype):
        counts[tuple(row)] = counts.get(tuple(row), 0) + 1
    hidden = hidden_unread(user.id)
    notified = sum(max(0, count - hidden[key]) for key, count in counts.items())
    return notified + reads_inbox.received_messages(user.id, True, None).count()


@bp.route('/account/notification/mark_as_read', methods=['POST'])
def mark_notification_read():
    """One notification read or unread: a message by alpha's message handler, any other by alpha's notification
    handler (the person's own, none hidden here)."""
    fields = arguments.fields()
    notification_id, read = fields.get('notification_id'), fields.get('read')
    if not isinstance(notification_id, int) or isinstance(notification_id, bool) or not isinstance(read, bool):
        raise Exception('invalid_request')
    if notification_id < 0:
        post_private_message_mark_as_read(arguments.auth(), {'private_message_id': -notification_id, 'read': read})
    else:
        put_user_notification_state(arguments.auth(), {'notif_id': notification_id, 'read_state': read})
    return success()


@bp.route('/account/notification/mark_as_read/all', methods=['POST'])
def mark_all_read():
    """Marks the person's whole inbox read."""
    post_user_mark_all_as_read(arguments.auth())
    return success()


def _message_response(alpha: dict):
    """PrivateMessageResponse, from alpha's."""
    return answer({'private_message_view': shapes.private_message_view(alpha['private_message_view'])})


@bp.route('/private_message', methods=['POST'])
def send_private_message():
    """Sends a private message, in alpha's rate limit bucket."""
    data = arguments.body(CreatePrivateMessageRequest)
    with limiter.shared_limit(MESSAGE_LIMIT, scope=MESSAGE_SCOPE, exempt_when=is_trusted_request):
        return _message_response(post_private_message(arguments.auth(), data))


@bp.route('/private_message', methods=['PUT'])
def edit_private_message():
    """Edits a message the person sent."""
    return _message_response(put_private_message(arguments.auth(), arguments.body(EditPrivateMessageRequest)))


@bp.route('/private_message', methods=['DELETE'])
def delete_private_message():
    """Deletes a message the person sent, or restores it."""
    return _message_response(post_private_message_delete(arguments.auth(),
                                                         arguments.body(DeletePrivateMessageRequest)))


@bp.route('/private_message/report', methods=['POST'])
def report_private_message():
    """Reports a message the person received."""
    alpha = post_private_message_report(arguments.auth(), arguments.body(ReportPrivateMessageRequest))
    return answer({'private_message_report_view': private_message_report_view(alpha['private_message_report_view'])})
