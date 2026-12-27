"""Direct messages from a Mastodon app, bridged to PieFed's chat. Mastodon's apps write and read a private message as a
status of `direct` visibility; PieFed's are one-to-one chats (Conversation, ChatMessage).

A `direct` status naming one other person is a chat message to them, sent through the web chat's own send
(app.chat.util.send_message). Its leading mentions are how the app addresses it and are left out. A `direct` reply to a
chat message goes into that chat. Who may message whom is app.mastodon.direct.may_message's rule. A group (two
recipients or more) is refused.

A chat message reads as a `direct` status, to the conversation's members alone. Its id is the message's own, below
2**32, where no post's or comment's is (app.mastodon.ids); it replies to the message before it.

/api/v1/conversations lists, reads and hides the person's chats; a message to them is a `mention` notification
(app.mastodon.kinds)."""
import re

from flask import g, jsonify, request
from sqlalchemy import and_, func, or_, select

from app.extensions import db
from app.chat import membership
from app.chat.util import send_message
from app.constants import NOTIF_MESSAGE, SRC_API
from app.local_only import found_here, without_hidden_conversations, without_local_only_actors
from app.mastodon import bp
from app.mastodon.direct import may_message
from app.mastodon.entities import account, timestamp
from app.mastodon.paging import DEFAULT_LIMIT, MAX_LIMIT, links
from app.mastodon.statuses import attachment
from app.models import ChatMessage, Conversation, Notification, User, conversation_member
from app.oauth_server.protect import require_oauth
from app.reads import users as reads_users
from app.shared.tasks import task_selector

CHAT_ID_LIMIT = 2 ** 31  # a message's id; every post's and comment's status id is at least 2**32
MAX_CONTEXT = 40
MAX_CONVERSATIONS = 40
MENTION = re.compile(r'(?<![\w@])@([A-Za-z0-9_.-]+)(?:@([A-Za-z0-9.-]+\.[A-Za-z]{2,}))?')
LEADING_MENTIONS = re.compile(r'^(?:\s*@[A-Za-z0-9_.-]+(?:@[A-Za-z0-9.-]+\.[A-Za-z]{2,})?)+\s*')


class DirectRefused(Exception):
    """A direct message refused: the words and the status its route answers with. Raised by the write functions here,
    and by the C2S API's use of them."""
    def __init__(self, message: str, status: int = 422):
        """`message` is shown to the person; `status` is 422 unless given."""
        super().__init__(message)
        self.status = status


def find_chat(raw) -> ChatMessage | None:
    """The chat message a status id names (any id below 2**31), deleted or not, or None."""
    raw = str(raw or '')
    if not raw.isdigit() or len(raw) > 10 or not 0 < int(raw) < CHAT_ID_LIMIT:
        return None
    return db.session.get(ChatMessage, int(raw))


def _in(conversation_id: int, viewer_id: int) -> bool:
    """Whether the viewer is in the conversation now (joined, not left) and it is not hidden here."""
    found = membership.member(conversation_id, viewer_id)
    if found is None or not found.joined:
        return False
    return without_hidden_conversations(Conversation.query.filter(Conversation.id == conversation_id),
                                        Conversation.id).first() is not None


def readable_chat(message: ChatMessage | None, viewer_id: int | None) -> bool:
    """Whether the viewer may read the message: theirs or to them, in a conversation they are in and that is not
    hidden here, not deleted."""
    return message is not None and not message.deleted and message.recipient_id is not None and \
        viewer_id in (message.sender_id, message.recipient_id) and _in(message.conversation_id, viewer_id)


def conversation_messages(conversation_id: int):
    """A conversation's messages that are neither deleted nor without a recipient."""
    return ChatMessage.query.filter(ChatMessage.conversation_id == conversation_id, ChatMessage.deleted.is_(False),
                                    ChatMessage.recipient_id.isnot(None))


def _before(message: ChatMessage):
    """The conversation's messages before `message`, newest first."""
    return conversation_messages(message.conversation_id).filter(ChatMessage.id < message.id).order_by(ChatMessage.id.desc())


def chat_status(message: ChatMessage, viewer_id: int) -> dict:
    """The message as Mastodon's Status (direct), as its conversation's member `viewer_id` is shown it."""
    sender = db.session.get(User, message.sender_id)
    conversation = db.session.get(Conversation, message.conversation_id)
    others = [person for person in conversation.members if person.id != message.sender_id]
    previous = _before(message).first()
    entity = {
        'id': str(message.id), 'uri': message.ap_id or '', 'url': None,
        'created_at': timestamp(message.created_at), 'edited_at': None,
        'account': account(sender, viewer_id), 'content': message.body_html or '', 'visibility': 'direct',
        'sensitive': False, 'spoiler_text': '',
        'media_attachments': [attachment(file) for file in message.files if file.view_url()],
        'application': None,
        'mentions': [{'id': str(person.id), 'username': person.user_name, 'acct': account(person, viewer_id)['acct'],
                      'url': account(person, viewer_id)['url']} for person in others],
        'tags': [], 'emojis': [], 'reblogs_count': 0, 'favourites_count': 0, 'replies_count': 0,
        'in_reply_to_id': str(previous.id) if previous else None,
        'in_reply_to_account_id': str(previous.sender_id) if previous else None,
        'reblog': None, 'poll': None, 'card': None, 'quote': None, 'language': None, 'text': None,
        'favourited': False, 'reblogged': False, 'muted': False, 'bookmarked': False, 'pinned': False,
    }
    return entity


def chat_context(message: ChatMessage, viewer_id: int) -> dict:
    """Its conversation either side of it, oldest first: ancestors before it, descendants after."""
    before = list(reversed(_before(message).limit(MAX_CONTEXT).all()))
    after = conversation_messages(message.conversation_id).filter(ChatMessage.id > message.id).order_by(ChatMessage.id) \
        .limit(MAX_CONTEXT).all()
    return {'ancestors': [chat_status(row, viewer_id) for row in before],
            'descendants': [chat_status(row, viewer_id) for row in after]}


def delete_chat(message: ChatMessage, viewer_id: int) -> dict:
    """One's own message, deleted as the web and Pixelfed's app delete one, and federated; its status as it was."""
    if message.sender_id != viewer_id:
        raise DirectRefused('Record not found', 404)
    entity = chat_status(message, viewer_id)
    entity['text'] = message.body or ''
    message.deleted = True
    db.session.commit()
    task_selector('delete_pm', message_id=message.id)
    return entity


def _person(name: str, host: str | None) -> User | None:
    """The person a mention names, or None for nobody and for one hidden here alike, so an answer tells nobody which."""
    remote_named = and_(func.lower(User.user_name) == name.lower(), func.lower(User.ap_domain) == host.lower()) \
        if host else None
    try:
        person = reads_users.person_named(name.lower(), host.lower() if host else None, remote_named)
    except Exception:
        return None
    return visible_person(person)


def visible_person(person: User) -> User | None:
    """`person`, if a direct message may name them: not hidden here, not deleted, and not a local-only actor of
    another domain; else None (one answer for all three). The C2S API asks it of a person found by URL."""
    try:
        reads_users.refuse_hidden_person(person, True)
    except Exception:
        return None
    return without_local_only_actors(User.query.filter(User.id == person.id, User.deleted.is_(False)), User,
                                     True).first()


def _recipient(text: str, sender: User) -> User:
    """The one person the text's mentions name, the sender aside. Raises DirectRefused for nobody or for more than
    one."""
    named = {(name.lower(), (host or '').lower()) for name, host in MENTION.findall(text)}
    people, nobody = [], False
    for name, host in named:
        person = _person(name, host or None)
        if person is None:
            nobody = True
        elif person.id != sender.id and person.id not in [found.id for found in people]:
            people.append(person)
    if nobody and not people:
        raise DirectRefused('Record not found', 404)
    if not people:
        raise DirectRefused('Validation failed: a direct message names the one person it is to')
    if len(people) > 1 or nobody:
        raise DirectRefused('Validation failed: a conversation here is with one person: group chats are not '
                            'supported')
    return people[0]


def write_direct(text: str, files: list, reply_to) -> ChatMessage:
    """The chat message a `direct` status is; refusals are DirectRefused."""
    me = g.oauth_user
    if reply_to:
        parent = find_chat(reply_to)
        if not readable_chat(parent, me.id):
            raise DirectRefused('Record not found', 404)
        conversation = db.session.get(Conversation, parent.conversation_id)
    else:
        conversation = _conversation_with(me, _recipient(text, me))
    return _send(me, conversation, text, files)


def write_direct_to(recipient: User, text: str, files: list) -> ChatMessage:
    """A chat message to `recipient`, already found and checked with visible_person (the C2S API's Create of a Note
    addressed to one person); refusals are DirectRefused, as write_direct's."""
    me = g.oauth_user
    return _send(me, _conversation_with(me, recipient), text, files)


def _conversation_with(me: User, recipient: User) -> Conversation:
    """The chat the two already have, or a new one, when the sender may message the recipient; else DirectRefused."""
    refusal = may_message(me, recipient)
    if refusal:
        raise DirectRefused(refusal[0].get_json()['error'], refusal[1])
    return Conversation.find_existing_conversation(recipient=recipient, sender=me) or \
        membership.start_conversation(me, recipient)


def _send(me: User, conversation: Conversation, text: str, files: list) -> ChatMessage:
    """Sends a message into the conversation, asking again whether each member may be messaged, and brings the chat back
    for anyone who left it. Raises DirectRefused for that rule, or for a message with neither words nor files."""
    for other in conversation.members:
        refusal = None if other.id == me.id else may_message(me, other)
        if refusal:
            raise DirectRefused(refusal[0].get_json()['error'], refusal[1])
    body = LEADING_MENTIONS.sub('', text, count=1).strip()
    if not body and not files:
        raise DirectRefused("Validation failed: Text can't be blank")
    for person in conversation.members:
        membership.update_member(conversation.id, person.id, joined=True)
    return send_message(body, conversation.id, user=me, src=SRC_API, files=files)


def member_conversation(raw) -> Conversation | None:
    """The conversation an id names, if the signed-in person is in it and it is not hidden here; else None."""
    raw = str(raw)
    if not raw.isdigit() or len(raw) > 10 or int(raw) >= CHAT_ID_LIMIT:
        return None
    conversation = found_here(Conversation, int(raw))
    return conversation if conversation is not None and _in(conversation.id, g.oauth_user.id) else None


def unread_messages(conversation: Conversation, viewer_id: int):
    """The conversation's messages to the viewer that they have not read."""
    return conversation_messages(conversation.id).filter(ChatMessage.recipient_id == viewer_id, ChatMessage.read.is_(False))


def conversation_entity(conversation: Conversation) -> dict:
    """Mastodon's Conversation, as the signed-in person sees it."""
    viewer_id = g.oauth_user.id
    last = conversation_messages(conversation.id).order_by(ChatMessage.id.desc()).first()
    return {'id': str(conversation.id), 'unread': unread_messages(conversation, viewer_id).first() is not None,
            'accounts': [account(person, viewer_id) for person in conversation.members if person.id != viewer_id],
            'last_status': chat_status(last, viewer_id) if last else None}


def _not_found():
    """Mastodon's 404 answer."""
    return jsonify({'error': 'Record not found'}), 404


def listed_conversations(viewer_id: int):
    """The person's chats an app lists: joined, not hidden by them or here, holding a message. The conversations list
    and the direct stream (app.mastodon.streaming.render) both ask it."""
    member = conversation_member.c
    query = Conversation.query.join(conversation_member, and_(member.conversation_id == Conversation.id,
                                                              member.user_id == viewer_id)) \
        .filter(member.joined.is_(True), member.hidden.is_(False),
                select(ChatMessage.id).where(ChatMessage.conversation_id == Conversation.id,
                                             ChatMessage.deleted.is_(False)).exists())
    return without_hidden_conversations(query, Conversation.id)


def conversations_after(viewer_id: int, max_id: str, limit: int) -> list[Conversation]:
    """At most `limit` of the listed conversations, the newest activity first, those past the conversation `max_id`
    names (from the start when it names none). The C2S API's list asks it too."""
    query = listed_conversations(viewer_id)
    if max_id.isdigit() and int(max_id) < CHAT_ID_LIMIT and (bound := db.session.get(Conversation, int(max_id))):
        stamp = bound.updated_at or bound.created_at
        query = query.filter((func.coalesce(Conversation.updated_at, Conversation.created_at) < stamp) |
                             ((func.coalesce(Conversation.updated_at, Conversation.created_at) == stamp) &
                              (Conversation.id < bound.id)))
    return query.order_by(func.coalesce(Conversation.updated_at, Conversation.created_at).desc(),
                          Conversation.id.desc()).limit(limit).all()


@bp.route('/api/v1/conversations')
@require_oauth('read:statuses')
def conversations():
    """The person's chats, newest first (as the web lists them): joined, not hidden, holding a message; `max_id` a
    conversation's id, for the next page."""
    limit = request.args.get('limit', '')
    limit = min(max(int(limit), 1), MAX_CONVERSATIONS) if limit.isdigit() else 20
    rows = conversations_after(g.oauth_user.id, request.args.get('max_id', ''), limit)
    response = jsonify([conversation_entity(row) for row in rows])
    if len(rows) == limit:
        response.headers['Link'] = f'<{request.base_url}?max_id={rows[-1].id}&limit={limit}>; rel="next"'
    return response


@bp.route('/api/v1/conversations/<int:conversation_id>/read', methods=['POST'])
@require_oauth('write:conversations')
def read_conversation(conversation_id):
    """Its messages to the viewer read, with their notifications (as Pixelfed's app reads one)."""
    conversation = member_conversation(conversation_id)
    if conversation is None:
        return _not_found()
    me = g.oauth_user
    read_ids = set()
    for message in unread_messages(conversation, me.id).all():
        message.read = True
        read_ids.add(message.id)
    for notification in Notification.query.filter_by(user_id=me.id, notif_type=NOTIF_MESSAGE,
                                                      subtype='chat_message', read=False):
        if (notification.targets or {}).get('message_id') in read_ids:
            notification.read = True
            me.unread_notifications = max((me.unread_notifications or 0) - 1, 0)
    db.session.commit()
    return jsonify(conversation_entity(conversation))


@bp.route('/api/v1/conversations/<int:conversation_id>', methods=['DELETE'])
@require_oauth('write:conversations')
def hide_conversation(conversation_id):
    """Out of the viewer's list, as the web hides one: its messages stay, and a new one brings it back."""
    conversation = member_conversation(conversation_id)
    if conversation is None:
        return _not_found()
    membership.update_member(conversation.id, g.oauth_user.id, hidden=True)
    return jsonify({})


@bp.route('/api/v1/timelines/direct')
@require_oauth('read:statuses')
def direct_timeline():
    """Mastodon's direct timeline: the person's chat messages, sent and received, as direct statuses, newest first,
    cut by message id (`max_id`, `since_id`, `min_id`)."""
    me = g.oauth_user.id
    query = ChatMessage.query.filter(ChatMessage.deleted.is_(False), ChatMessage.recipient_id.isnot(None),
                                     or_(ChatMessage.sender_id == me, ChatMessage.recipient_id == me))
    bounds = {name: int(raw) for name in ('max_id', 'since_id', 'min_id')
              if (raw := request.args.get(name, '')).isdigit() and int(raw) < CHAT_ID_LIMIT}
    if 'max_id' in bounds:
        query = query.filter(ChatMessage.id < bounds['max_id'])
    if 'since_id' in bounds:
        query = query.filter(ChatMessage.id > bounds['since_id'])
    ascending = 'min_id' in bounds
    if ascending:
        query = query.filter(ChatMessage.id > bounds['min_id'])
    limit = request.args.get('limit', '')
    limit = min(max(int(limit), 1), MAX_LIMIT) if limit.isdigit() and len(limit) < 10 else DEFAULT_LIMIT
    rows = query.order_by(ChatMessage.id.asc() if ascending else ChatMessage.id.desc()).limit(limit).all()
    if ascending:
        rows.reverse()
    response = jsonify([chat_status(row, me) for row in rows if readable_chat(row, me)])
    if rows:
        response.headers['Link'] = links(str(rows[0].id), str(rows[-1].id))
    return response
