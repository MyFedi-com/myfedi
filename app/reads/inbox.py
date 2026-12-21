"""A person's inbox and their own post lists, as Lemmy 1.0 lists them (spec 2026-11-30-lemmy-v4-design §4, §5): the
notifications the web's notification page lists, the private messages they received, and the posts they read or hid.
Model rows and queries only: views and paging stay with the caller (as app.reads.users)."""
from sqlalchemy import and_, desc, or_, text

from app.extensions import db
from app.constants import NOTIF_COMMUNITY, NOTIF_FEED, NOTIF_MENTION, NOTIF_POST, NOTIF_REPLY, NOTIF_TOPIC, \
    NOTIF_USER, POST_STATUS_REVIEWING
from app.local_only import without_hidden_conversations, without_hidden_here
from app.models import ChatMessage, Notification, Post, hidden_posts, read_posts
from app.visibility import visible_to_clause

# PieFed's notifications as Lemmy 1.0's kinds: what each is about, a comment or a post
KINDS = {NOTIF_REPLY: 'reply', NOTIF_POST: 'reply', NOTIF_MENTION: 'mention', NOTIF_USER: 'subscribed',
         NOTIF_COMMUNITY: 'subscribed', NOTIF_TOPIC: 'subscribed', NOTIF_FEED: 'subscribed'}


# The merged list's order is (time, rank, id), newest first: a message ranks below a notification of the same time
NOTIFICATION_RANK, MESSAGE_RANK = 1, 0


def _before(query, model, rank: int, before: tuple | None):
    """`query` from after the entry `before` (its time, rank and id) in the merged list's order (a keyset)."""
    if before is None:
        return query
    time, before_rank, before_id = before
    if rank < before_rank:
        return query.filter(model.created_at <= time)
    if rank > before_rank:
        return query.filter(model.created_at < time)
    return query.filter(or_(model.created_at < time, and_(model.created_at == time, model.id < before_id)))


def notifications(user_id: int, kinds: set[str], unread_only: bool, creator_id: int | None,
                  before: tuple | None = None):
    """The person's notifications of Lemmy's `kinds`, newest first, from after `before` if given."""
    query = Notification.query.filter(Notification.user_id == user_id,
                                       Notification.notif_type.in_([kind for kind, name in KINDS.items()
                                                                    if name in kinds]))
    if unread_only:
        query = query.filter(Notification.read.is_(False))
    if creator_id is not None:
        query = query.filter(Notification.author_id == creator_id)
    query = _before(query, Notification, NOTIFICATION_RANK, before)
    return query.order_by(desc(Notification.created_at), desc(Notification.id))


def received_messages(user_id: int, unread_only: bool, creator_id: int | None, before: tuple | None = None):
    """The private messages the person received in conversations they have not left, none with an account hidden here
    (alpha's message list's rules), newest first, from after `before` if given."""
    joined = db.session.execute(text(
        'SELECT conversation_id FROM conversation_member WHERE user_id = :user_id AND joined = true'),
        {'user_id': user_id}).scalars().all()
    query = ChatMessage.query.filter(ChatMessage.recipient_id == user_id, ChatMessage.conversation_id.in_(joined))
    if unread_only:
        query = query.filter(ChatMessage.read.is_(False))
    if creator_id is not None:
        query = query.filter(ChatMessage.sender_id == creator_id)
    query = _before(query, ChatMessage, MESSAGE_RANK, before)
    return without_hidden_conversations(query, ChatMessage.conversation_id) \
        .order_by(desc(ChatMessage.created_at), desc(ChatMessage.id))


def _own_posts(table, column, user_id: int):
    """Posts in the person's `table` (read or hidden) they may still see: published, not deleted, visible to them and
    not hidden here, the latest marked first."""
    query = Post.query.join(table, column == Post.id).filter(table.c.user_id == user_id, Post.deleted.is_(False),
                                                             Post.status > POST_STATUS_REVIEWING,
                                                             visible_to_clause(Post, user_id))
    return without_hidden_here(query, Post, True).order_by(desc(Post.id))


def read_posts_of(user_id: int):
    return _own_posts(read_posts, read_posts.c.read_post_id, user_id)


def hidden_posts_of(user_id: int):
    return _own_posts(hidden_posts, hidden_posts.c.hidden_post_id, user_id)
