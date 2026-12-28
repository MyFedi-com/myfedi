"""A member's favourite custom emoji and the emoji search the reaction picker and the settings page share."""
import re

from sqlalchemy import and_, func, or_

from app.extensions import db
from app.models import Emoji, Instance, UserFavouriteEmoji
from app.storefront import hosted_instance_ids
from app.utils import unfiltered_emoji

FAVOURITE_EMOJI_MAX = 20
# The reaction picker's popular Unicode emoji, in order: the modern website's picker and the C2S picker read (stage 33)
POPULAR_REACTIONS = ('👍', '🎉', '❤️', '🚀', '💯', '🙏', '👀', '😆', '🤣', '🥰', '🤩', '🤔', '😎', '🥳', '🤯', '😢', '😠', '💀', '🤡',
                     '👏', '🍿', '🎯', '‼️', '🚩')
EMOJI_SEARCH_LIMIT = 48
EMOJI_SEARCH_CANDIDATES = 500
QUERY_MAX = 48
_TERM_SPLIT_RE = re.compile(r'[\s_\-]+')
_WORD_SPLIT_RE = re.compile(r'[_\-+]')


def search_terms(query: str | None) -> list[str]:
    """`query` as search terms: lowercased, colons dropped, cut to QUERY_MAX, split on spaces, `_` and `-`."""
    text = (query or '').lower().replace(':', '')[:QUERY_MAX]
    return [term for term in _TERM_SPLIT_RE.split(text) if term]


def _like(term: str) -> str:
    """`term` as an SQL LIKE pattern matching it anywhere, its own wildcards escaped by a backslash."""
    return '%' + term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


def _token_rank(token: str, term: str) -> int:
    """How `term` matches the shortcode `token` (colons dropped, lowercased): 0 the whole of it, 1 its start, 2 the
    start of one of its words, 3 anywhere, 4 not at all (an alias or category match)."""
    if token == term:
        return 0
    if token.startswith(term):
        return 1
    if any(word.startswith(term) for word in _WORD_SPLIT_RE.split(token)[1:]):
        return 2
    return 3 if term in token else 4


def search_emoji(query: str | None, limit: int = EMOJI_SEARCH_LIMIT) -> list[Emoji]:
    """The cache's emoji matching `query`, best first: every term in the token, aliases or category; ranked by how the
    first term matches the token, then ours, trusted instances', others'; then the shorter token. One per token and
    image. Nothing for a query without terms."""
    terms = search_terms(query)
    if not terms:
        return []
    token, aliases, category = func.lower(Emoji.token), func.lower(func.coalesce(Emoji.aliases, '')), \
        func.lower(func.coalesce(Emoji.category, ''))
    matches = [or_(token.like(_like(term), escape='\\'), aliases.like(_like(term), escape='\\'),
                   category.like(_like(term), escape='\\')) for term in terms]
    rows = unfiltered_emoji(db.session.query(Emoji, Instance.trusted)
                             .outerjoin(Instance, Instance.id == Emoji.instance_id)
                             .filter(Emoji.token.isnot(None), Emoji.url.isnot(None), and_(*matches))) \
        .order_by(func.length(Emoji.token), Emoji.id).limit(EMOJI_SEARCH_CANDIDATES).all()
    ours = hosted_instance_ids()

    def rank(row):
        emoji, trusted = row
        bare = emoji.token.strip(':').lower()
        source = 0 if emoji.instance_id in ours else 1 if trusted else 2
        return _token_rank(bare, terms[0]), source, len(bare), bare, emoji.id

    found, seen = [], set()
    for emoji, _ in sorted(rows, key=rank):
        key = (emoji.token.lower(), emoji.url)
        if key not in seen:
            seen.add(key)
            found.append(emoji)
            if len(found) == limit:
                break
    return found


def favourite_emoji(user_id: int) -> list[Emoji]:
    """`user_id`'s favourites, in their order, less any the admin's emoji filter now excludes or with no image."""
    query = db.session.query(Emoji).join(UserFavouriteEmoji, UserFavouriteEmoji.emoji_id == Emoji.id) \
        .filter(UserFavouriteEmoji.user_id == user_id, Emoji.token.isnot(None), Emoji.url.isnot(None)) \
        .order_by(UserFavouriteEmoji.position, UserFavouriteEmoji.id)
    return unfiltered_emoji(query).all()


def _rows(user_id: int) -> list[UserFavouriteEmoji]:
    """`user_id`'s favourite rows in their order, those `favourite_emoji` leaves out included."""
    return db.session.query(UserFavouriteEmoji).filter_by(user_id=user_id) \
        .order_by(UserFavouriteEmoji.position, UserFavouriteEmoji.id).all()


def _renumber(rows: list[UserFavouriteEmoji]) -> None:
    """Give `rows` positions 0, 1, 2 ... in the order given. The caller commits."""
    for position, row in enumerate(rows):
        row.position = position


def add_favourite(user_id: int, emoji_id: int) -> str:
    """Add the emoji to the end of `user_id`'s favourites. 'added', or why not: 'missing' (no such emoji, or one the
    filter excludes or with no image), 'already', 'full'."""
    emoji = unfiltered_emoji(db.session.query(Emoji).filter(Emoji.id == emoji_id, Emoji.token.isnot(None),
                                                             Emoji.url.isnot(None))).first()
    if emoji is None:
        return 'missing'
    rows = _rows(user_id)
    if any(row.emoji_id == emoji_id for row in rows):
        return 'already'
    if len(rows) >= FAVOURITE_EMOJI_MAX:
        return 'full'
    _renumber(rows)
    db.session.add(UserFavouriteEmoji(user_id=user_id, emoji_id=emoji_id, position=len(rows)))
    db.session.commit()
    return 'added'


def remove_favourite(user_id: int, emoji_id: int) -> bool:
    """Take the emoji off `user_id`'s favourites. Whether it was on them."""
    rows = _rows(user_id)
    gone = [row for row in rows if row.emoji_id == emoji_id]
    for row in gone:
        db.session.delete(row)
    _renumber([row for row in rows if row.emoji_id != emoji_id])
    db.session.commit()
    return bool(gone)


def move_favourite(user_id: int, emoji_id: int, step: int) -> bool:
    """Move the emoji one place earlier (`step` -1) or later (+1) in `user_id`'s favourites. Whether it moved."""
    rows = _rows(user_id)
    index = next((i for i, row in enumerate(rows) if row.emoji_id == emoji_id), None)
    if index is None or not 0 <= index + step < len(rows):
        return False
    rows[index], rows[index + step] = rows[index + step], rows[index]
    _renumber(rows)
    db.session.commit()
    return True
