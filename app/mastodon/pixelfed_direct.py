"""Pixelfed's older chat API (`/api/v1.1/direct/thread*`, and the same under `/api/pixelfed/v1`), which the official app
calls: a thread is the conversation with one person, named by their account id. It is built on app.mastodon.direct's
helpers and the web chat's own send (app.chat.util.send_message), in Pixelfed's DirectMessageController's shapes."""
from flask import g, jsonify, request

from app.extensions import db
from app.chat import membership
from app.chat.util import send_message
from app.constants import SRC_API
from app.local_only import without_local_only_actors
from app.mastodon import bp
from app.mastodon.direct import _messages, mark_read, may_message, message_entity, whole_number
from app.mastodon.entities import account
from app.mastodon.instance import MAX_CHARACTERS
from app.mastodon.media import store_upload
from app.models import ChatMessage, Conversation, File, User
from app.oauth_server.protect import require_oauth
from app.shared.tasks import task_selector

THREAD_PAGE = 8
PREFIXES = ('/api/v1.1/direct', '/api/pixelfed/v1/direct')


def _refused(reason: str, status: int = 422):
    """An error answer in Pixelfed's shape."""
    return jsonify({'error': reason}), status


def _fields() -> dict:
    """The request's fields: a JSON object, else the form over the query string."""
    fields = request.get_json(silent=True)
    return fields if isinstance(fields, dict) else {**request.args.to_dict(), **request.form.to_dict()}


def _person(value) -> User | None:
    """The account an id names, not oneself, not deleted, not local-only off its domain."""
    number = whole_number(value)
    if number is None or number == g.oauth_user.id:
        return None
    return without_local_only_actors(User.query.filter(User.id == number, User.deleted.is_(False)), User,
                                     True).first()


def _conversation(person: User) -> Conversation | None:
    """The viewer's conversation with `person`, if they are still in one."""
    conversation = Conversation.find_existing_conversation(recipient=person, sender=g.oauth_user)
    found = membership.member(conversation.id, g.oauth_user.id) if conversation is not None else None
    return conversation if found is not None and found.joined else None


def legacy_message(message: ChatMessage) -> dict:
    """Pixelfed's older direct message, from app.mastodon.direct's."""
    entity = message_entity(message, g.oauth_user.id)
    pictures = [{'url': picture['url'], 'type': picture['type']} for picture in entity['media']]
    return {'id': entity['id'], 'hidden': False, 'isAuthor': entity['is_author'], 'type': entity['type'],
            'text': entity['text'], 'media': pictures[0]['url'] if pictures else None, 'carousel': pictures,
            'created_at': entity['created_at'], 'timeAgo': '', 'seen': bool(message.read),
            'reportId': entity['id'], 'meta': None}


def _route(rule: str, **options):
    """Registers a view under both PREFIXES."""
    def decorator(view):
        for prefix in PREFIXES:
            bp.add_url_rule(prefix + rule, endpoint=view.__name__ + ('' if prefix == PREFIXES[0] else '_pixelfed'),
                            view_func=view, **options)
        return view
    return decorator


@_route('/thread')
@require_oauth('read')
def direct_thread():
    """The conversation with the account `pid`, eight messages a page: `max_id` back in time, `min_id` since."""
    person = _person(request.args.get('pid'))
    if person is None:
        return _refused('Record not found', 404)
    max_id, min_id = (whole_number(request.args[name]) if request.args.get(name) else 0 for name in ('max_id', 'min_id'))
    if max_id is None or min_id is None:
        return _refused('max_id and min_id are message ids')
    conversation = _conversation(person)
    rows, muted = [], False
    if conversation is not None:
        muted = membership.member(conversation.id, g.oauth_user.id).muted
        query = _messages(conversation)
        if min_id:
            rows = list(reversed(query.filter(ChatMessage.id > min_id).order_by(ChatMessage.id).limit(THREAD_PAGE)
                                 .all()))
        else:
            if max_id:
                query = query.filter(ChatMessage.id < max_id)
            rows = query.order_by(ChatMessage.id.desc()).limit(THREAD_PAGE).all()
    entity = account(person, g.oauth_user.id)
    return jsonify({'id': str(person.id), 'name': entity['display_name'], 'username': entity['acct'],
                    'avatar': entity['avatar'], 'url': entity['url'], 'muted': bool(muted),
                    'isLocal': person.is_local(), 'domain': None if person.is_local() else person.ap_domain,
                    'created_at': entity['created_at'], 'updated_at': entity['created_at'], 'timeAgo': '',
                    'lastMessage': '', 'messages': [legacy_message(row) for row in rows],
                    'conversation_id': str(conversation.id) if conversation is not None else None})


def _send(person: User, text: str, pictures: list[File]):
    """Text or photos to `person`, in the conversation with them, found or started (a request of theirs unless they
    follow the sender), through the web chat's own send."""
    refusal = may_message(g.oauth_user, person)
    if refusal:
        return refusal
    conversation = Conversation.find_existing_conversation(recipient=person, sender=g.oauth_user) or \
        membership.start_conversation(g.oauth_user, person)
    for member in conversation.members:
        membership.update_member(conversation.id, member.id, joined=True)
    membership.update_member(conversation.id, g.oauth_user.id, hidden=False)
    return send_message(text, conversation.id, user=g.oauth_user, src=SRC_API, files=pictures)


@_route('/thread/send', methods=['POST'])
@require_oauth('write')
def direct_thread_send():
    """Sends text to the account `to_id`."""
    fields = _fields()
    person = _person(fields.get('to_id'))
    if person is None:
        return _refused('Record not found', 404)
    text = fields.get('message')
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_CHARACTERS or \
            fields.get('type') not in ('text', 'emoji'):
        return _refused(f'A message is text of 1 to {MAX_CHARACTERS} characters, of type text or emoji')
    sent = _send(person, text, [])
    return jsonify(legacy_message(sent)) if isinstance(sent, ChatMessage) else sent


@_route('/thread/media', methods=['POST'])
@require_oauth('write')
def direct_thread_media():
    """A photo sent to `to_id`, stored as /api/v2/media stores one, with `message` beside it if given."""
    fields = _fields()
    person = _person(fields.get('to_id'))
    if person is None:
        return _refused('Record not found', 404)
    upload = request.files.get('file')
    text = fields.get('message') or ''
    if upload is None or not upload.filename or not isinstance(text, str) or len(text) > MAX_CHARACTERS:
        return _refused(f'file is a photo, and message at most {MAX_CHARACTERS} characters')
    refusal = may_message(g.oauth_user, person)
    if refusal:
        return refusal
    picture = store_upload(upload)
    if not isinstance(picture, File):
        return picture
    sent = _send(person, text, [picture])
    return jsonify({'id': str(sent.id), 'reportId': str(sent.id), 'type': legacy_message(sent)['type'],
                    'url': legacy_message(sent)['media']})


@_route('/thread/message', methods=['DELETE'])
@require_oauth('write')
def direct_thread_delete():
    """One's own message deleted, as the conversations API deletes it, and federated."""
    number = whole_number(_fields().get('id'))
    message = ChatMessage.query.filter_by(id=number, sender_id=g.oauth_user.id, deleted=False).first() \
        if number else None
    if message is None or _conversation_of(message) is None:
        return _refused('Record not found', 404)
    message.deleted = True
    db.session.commit()
    task_selector('delete_pm', message_id=message.id)
    return jsonify([200])


def _conversation_of(message: ChatMessage):
    """The message's conversation id, if the viewer is still in it."""
    found = membership.member(message.conversation_id, g.oauth_user.id)
    return message.conversation_id if found is not None and found.joined else None


def _mute(muted: bool):
    """Sets whether the viewer mutes the conversation with the account `id`."""
    person = _person(_fields().get('id'))
    conversation = _conversation(person) if person is not None else None
    if conversation is None:
        return _refused('Record not found', 404)
    membership.update_member(conversation.id, g.oauth_user.id, muted=muted)
    return jsonify([200])


@_route('/thread/mute', methods=['POST'])
@require_oauth('write')
def direct_thread_mute():
    """Mutes the conversation with one person."""
    return _mute(True)


@_route('/thread/unmute', methods=['POST'])
@require_oauth('write')
def direct_thread_unmute():
    """Unmutes it."""
    return _mute(False)


@_route('/thread/read', methods=['POST'])
@require_oauth('write')
def direct_thread_read():
    """The messages from `pid` from `sid` on marked read, with their notifications; their ids, as Pixelfed answers."""
    fields = _fields()
    person, since = _person(fields.get('pid')), whole_number(fields.get('sid'))
    conversation = _conversation(person) if person is not None else None
    if conversation is None or since is None:
        return jsonify([])
    me = g.oauth_user
    read_ids = mark_read(me, _messages(conversation).filter(
        ChatMessage.sender_id == person.id, ChatMessage.recipient_id == me.id, ChatMessage.read.is_(False),
        ChatMessage.id >= since))
    return jsonify([str(number) for number in sorted(read_ids)])
