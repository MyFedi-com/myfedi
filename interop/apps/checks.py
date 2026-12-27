"""What a step did, read back from PieFed's database, so a step that writes passes when PieFed has its result, not when
the app says it is done. The checks wait (bounded) for what an app's request changes, since an app's call can land a
moment after its screen changes, and some go through Celery.

The apps-runner reaches PieFed's Postgres over the stack's network (stack_state.DSN), as the snapshot does."""
import psycopg

from interop.apps import stack_state
from interop.clients import wait_for


def rows(query: str, *args) -> list[tuple]:
    """What `query` answers now."""
    with psycopg.connect(stack_state.DSN, autocommit=True) as connection, connection.cursor() as cursor:
        cursor.execute(query, args)
        return cursor.fetchall()


def eventually(what: str, query: str, *args, timeout: float = 60.0) -> list[tuple]:
    """The rows `query` answers once it answers any, or AssertionError naming `what`."""
    try:
        return wait_for(lambda: rows(query, *args), timeout=timeout, interval=1)
    except AssertionError:
        raise AssertionError(f'PieFed never had {what} ({timeout:.0f}s)') from None


def never(what: str, query: str, *args, timeout: float = 60.0) -> None:
    """Wait until `query` answers no rows (a removal, an unfollow), or AssertionError naming `what`."""
    try:
        wait_for(lambda: not rows(query, *args), timeout=timeout, interval=1)
    except AssertionError:
        raise AssertionError(f'PieFed still had {what} ({timeout:.0f}s)') from None


def user_id(name: str) -> int:
    """A local account's id."""
    return rows('SELECT id FROM "user" WHERE user_name = %s AND ap_id IS NULL ORDER BY id LIMIT 1', name)[0][0]


def post_vote(user: int, post: int, effect: int = 1):
    """A vote on a post: up, or down with `effect` -1."""
    sign = '>' if effect > 0 else '<'
    return eventually(f'the vote on post {post}',
                      f'SELECT effect FROM post_vote WHERE user_id = %s AND post_id = %s AND effect {sign} 0', user, post)


def comment_vote(user: int, comment: int, effect: int = 1):
    """A vote on a comment: up, or down with `effect` -1."""
    sign = '>' if effect > 0 else '<'
    return eventually(f'the vote on comment {comment}', f'SELECT effect FROM post_reply_vote WHERE user_id = %s AND '
                      f'post_reply_id = %s AND effect {sign} 0', user, comment)


def saved(user: int, post: int):
    """The post bookmarked."""
    return eventually(f'post {post} saved', 'SELECT 1 FROM post_bookmark WHERE user_id = %s AND post_id = %s', user, post)


def member(user: int, community: int):
    """The community joined."""
    return eventually(f'the membership of community {community}', 'SELECT 1 FROM community_member WHERE user_id = %s '
                      'AND community_id = %s AND is_banned = false', user, community)


def not_member(user: int, community: int):
    """The community left."""
    never(f'the membership of community {community}',
          'SELECT 1 FROM community_member WHERE user_id = %s AND community_id = %s', user, community)


def follows(user: int, other: int):
    """The user followed."""
    return eventually(f'a follow of user {other}', 'SELECT 1 FROM user_follower WHERE local_user_id = %s AND '
                      'remote_user_id = %s AND is_inward = false', user, other)


def not_follows(user: int, other: int):
    """The user no longer followed."""
    never(f'a follow of user {other}', 'SELECT 1 FROM user_follower WHERE local_user_id = %s AND remote_user_id = %s '
          'AND is_inward = false', user, other)


def blocks_user(user: int, other: int):
    """The user blocked."""
    return eventually(f'a block of user {other}', 'SELECT 1 FROM user_block WHERE blocker_id = %s AND blocked_id = %s',
                      user, other)


def mutes_user(user: int, other: int):
    """The user muted."""
    return eventually(f'a mute of user {other}', 'SELECT 1 FROM user_mute WHERE muter_id = %s AND muted_id = %s',
                      user, other)


def blocks_community(user: int, community: int):
    """The community blocked."""
    return eventually(f'a block of community {community}',
                      'SELECT 1 FROM community_block WHERE user_id = %s AND community_id = %s', user, community)


def reported_post(user: int, post: int):
    """The post reported, with the reasons given."""
    return eventually(f'a report of post {post}', 'SELECT reasons FROM report WHERE reporter_id = %s AND '
                      'suspect_post_id = %s', user, post)


def poll_vote(user: int, post: int):
    """The choice made in a poll."""
    return eventually(f'a vote in poll {post}', 'SELECT choice_id FROM poll_choice_vote WHERE user_id = %s AND '
                      'post_id = %s', user, post)


def bio(user: int, text: str):
    """`text` in the user's profile."""
    return eventually('the new bio', 'SELECT 1 FROM "user" WHERE id = %s AND about LIKE %s', user, f'%{text}%')


def boosted(user: int, post: int):
    """The post boosted."""
    return eventually(f'a boost of post {post}', 'SELECT 1 FROM post_boost WHERE user_id = %s AND post_id = %s',
                      user, post)


def filter_with(user: int, keyword: str):
    """A filter on `keyword`."""
    return eventually(f'a filter of {keyword!r}', 'SELECT 1 FROM filter WHERE user_id = %s AND keywords LIKE %s',
                      user, f'%{keyword}%')


def post_titled(text: str, **columns):
    """The newest live post whose title holds `text`, with the columns asked for (id first)."""
    names = ', '.join(['id', *columns]) if columns else 'id'
    return eventually(f'a post titled {text!r}', f'SELECT {names} FROM post WHERE title LIKE %s AND deleted = false '
                      'ORDER BY id DESC LIMIT 1', f'%{text}%')[0]


def post_body(post: int, text: str):
    """An edit of a post: `text` in its body or title."""
    return eventually(f'the new text of post {post}', 'SELECT 1 FROM post WHERE id = %s AND (body LIKE %s OR title '
                      'LIKE %s)', post, f'%{text}%', f'%{text}%')


def post_gone(post: int):
    """The post deleted."""
    return eventually(f'post {post} deleted', 'SELECT 1 FROM post WHERE id = %s AND deleted = true', post)


def comment_with(post: int, text: str, parent: int | None = None):
    """The id of the live comment holding `text`, under `parent` if that is given."""
    clause = ' AND parent_id = %s' if parent is not None else ''
    return eventually(f'a comment {text!r}', 'SELECT id FROM post_reply WHERE post_id = %s AND body LIKE %s AND '
                      'deleted = false' + clause, post, f'%{text}%', *([parent] if parent is not None else []))[0][0]


def comment_body(comment: int, text: str):
    """An edit of a comment: `text` in its body."""
    return eventually(f'the new text of comment {comment}', 'SELECT 1 FROM post_reply WHERE id = %s AND body LIKE %s',
                      comment, f'%{text}%')


def comment_gone(comment: int):
    """The comment deleted."""
    return eventually(f'comment {comment} deleted', 'SELECT 1 FROM post_reply WHERE id = %s AND deleted = true',
                      comment)


def message_to(sender: int, recipient: int, text: str):
    """A chat message holding `text`."""
    return eventually(f'a message {text!r}', 'SELECT id FROM chat_message WHERE sender_id = %s AND recipient_id = %s '
                      'AND body LIKE %s', sender, recipient, f'%{text}%')


def post_with(text: str, user: int | None = None):
    """The newest live post whose title or body holds `text` (a Mastodon app's status: its words are the body, and
    the title is made from them), as (id, type, visibility, content_warning, language_id, community_id, nsfw)."""
    clause = ' AND user_id = %s' if user is not None else ''
    return eventually(f'a post holding {text!r}', 'SELECT id, type, visibility, content_warning, language_id, '
                      'community_id, nsfw FROM post WHERE (title LIKE %s OR body LIKE %s) AND deleted = false' + clause +
                      ' ORDER BY id DESC LIMIT 1', f'%{text}%', f'%{text}%',
                      *([user] if user is not None else []))[0]


def post_alt_text(post: int) -> str | None:
    """The alt text of a post's picture, None when it has no picture."""
    found = rows('SELECT f.alt_text FROM post p JOIN file f ON f.id = p.image_id WHERE p.id = %s', post)
    return found[0][0] if found else None


def language_id(code: str) -> int:
    """A language's id, by its code."""
    return rows('SELECT id FROM language WHERE code = %s', code)[0][0]
