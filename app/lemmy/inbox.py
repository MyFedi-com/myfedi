"""A person's inbox in Lemmy's API: the unread counts behind Jerboa's badge, replies, mentions and private messages,
marking them read, and sending, editing, deleting and reporting a message, over alpha's handlers, which let a person
edit and delete only their own message and report only one they received."""
from flask import jsonify, request
from marshmallow import EXCLUDE

from app.extensions import limiter
from app.api.alpha.routes import MESSAGE_LIMIT, MESSAGE_SCOPE
from app.trusted_request import is_trusted_request
from app.api.alpha.schema import CreatePrivateMessageRequest, DeletePrivateMessageRequest, \
    EditPrivateMessageRequest, ListPrivateMessagesRequest, MarkCommentAsReadRequest, MarkPrivateMessageAsReadRequest, \
    ReportPrivateMessageRequest, UserMentionsRequest, UserRepliesRequest
from app.api.alpha.utils.private_message import get_private_message_list, post_private_message, \
    post_private_message_delete, post_private_message_mark_as_read, post_private_message_report, put_private_message
from app.api.alpha.utils.reply import post_reply_mark_as_read
from app.api.alpha.utils.user import get_user_replies, get_user_unread_count, post_user_mark_all_as_read
from app.lemmy import arguments, bp, shapes

LISTED = ('sort', 'page', 'limit', 'unread_only')


def _query(schema) -> dict:
    """The query's inbox filters, loaded by alpha's schema."""
    raw = {name: request.args[name] for name in LISTED if request.args.get(name) not in (None, '')}
    return schema().load(raw, unknown=EXCLUDE)


@bp.route('/api/v3/user/unread_count')
def unread_count():
    """The person's unread replies, mentions and messages."""
    counts = get_user_unread_count(arguments.auth())
    return jsonify(replies=counts['replies'], mentions=counts['mentions'], private_messages=counts['private_messages'])


@bp.route('/api/v3/user/replies')
def replies():
    """The replies to the person."""
    alpha = get_user_replies(arguments.auth(), _query(UserRepliesRequest))
    return jsonify(replies=[shapes.inbox_view(view, 'comment_reply') for view in alpha['replies']])


@bp.route('/api/v3/user/mention')
def mentions():
    """The mentions of the person."""
    alpha = get_user_replies(arguments.auth(), _query(UserMentionsRequest), mentions=True)
    return jsonify(mentions=[shapes.inbox_view(view, 'person_mention') for view in alpha['replies']])


@bp.route('/api/v3/comment/mark_as_read', methods=['POST'])
def mark_reply_read():
    """Marks a reply read or unread."""
    alpha = post_reply_mark_as_read(arguments.auth(), arguments.body(MarkCommentAsReadRequest))
    return jsonify(comment_reply_view=shapes.inbox_view(alpha['comment_reply_view'], 'comment_reply'))


@bp.route('/api/v3/user/mention/mark_as_read', methods=['POST'])
def mark_mention_read():
    """A mention is marked read as alpha marks a reply: by its comment, whose notification it is."""
    data = arguments.body(MarkCommentAsReadRequest, {'person_mention_id': 'comment_reply_id'})
    alpha = post_reply_mark_as_read(arguments.auth(), data)
    return jsonify(person_mention_view=shapes.inbox_view(alpha['comment_reply_view'], 'person_mention'))


@bp.route('/api/v3/user/mark_all_as_read', methods=['POST'])
def mark_all_read():
    """Marks the whole inbox read. Lemmy answers the replies it marked; none are listed."""
    post_user_mark_all_as_read(arguments.auth())
    return jsonify(replies=[])


@bp.route('/api/v3/private_message/list')
def private_messages():
    """The person's private messages."""
    raw = {name: request.args[name] for name in ('page', 'limit', 'unread_only')
           if request.args.get(name) not in (None, '')}
    alpha = get_private_message_list(arguments.auth(), ListPrivateMessagesRequest().load(raw, unknown=EXCLUDE))
    return jsonify(private_messages=[shapes.private_message_view(view) for view in alpha['private_messages']])


@bp.route('/api/v3/private_message', methods=['POST'])
def send_private_message():
    """Sends a private message, in alpha's rate limit bucket."""
    data = arguments.body(CreatePrivateMessageRequest)
    with limiter.shared_limit(MESSAGE_LIMIT, scope=MESSAGE_SCOPE, exempt_when=is_trusted_request):
        alpha = post_private_message(arguments.auth(), data)
    return jsonify(private_message_view=shapes.private_message_view(alpha['private_message_view']))


@bp.route('/api/v3/private_message/mark_as_read', methods=['POST'])
def mark_private_message_read():
    """Marks a message received read or unread."""
    alpha = post_private_message_mark_as_read(arguments.auth(), arguments.body(MarkPrivateMessageAsReadRequest))
    return jsonify(private_message_view=shapes.private_message_view(alpha['private_message_view']))


@bp.route('/api/v3/private_message', methods=['PUT'])
def edit_private_message():
    """Edits a message the person sent."""
    alpha = put_private_message(arguments.auth(), arguments.body(EditPrivateMessageRequest))
    return jsonify(private_message_view=shapes.private_message_view(alpha['private_message_view']))


@bp.route('/api/v3/private_message/delete', methods=['POST'])
def delete_private_message():
    """Deletes a message the person sent, or restores it."""
    alpha = post_private_message_delete(arguments.auth(), arguments.body(DeletePrivateMessageRequest))
    return jsonify(private_message_view=shapes.private_message_view(alpha['private_message_view']))


@bp.route('/api/v3/private_message/report', methods=['POST'])
def report_private_message():
    """Reports a message the person received."""
    alpha = post_private_message_report(arguments.auth(), arguments.body(ReportPrivateMessageRequest))
    return jsonify(private_message_report_view=shapes.private_message_report_view(alpha['private_message_report_view']))
