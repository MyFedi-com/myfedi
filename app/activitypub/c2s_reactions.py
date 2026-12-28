"""Emoji reactions over C2S (stage 33). A reaction is the member's upvote carrying an emoji, as on the website
(`PostVote.emoji`, `PostReplyVote.emoji`): a read item says what reactions it has, which is the reader's and whether
they may react (E1); the outbox's Like with `content` reacts (E2, in app.activitypub.c2s); and the actor's
`reactionEmoji` address gives the picker the website's popular emoji, the owner's favourites and a search (E4)."""
import emoji as unicode_emoji

from app.activitypub import c2s_refusal
from app.activitypub.custom_emoji import reaction_emoji
from app.activitypub.c2s_settings import account_pages
from app.activitypub.person import reaction_emoji_url
from app.constants import EMOJI_MAX_LENGTH
from app.emoji_favourites import POPULAR_REACTIONS, QUERY_MAX, favourite_emoji, search_emoji
from app.extensions import db
from app.models import Emoji, Post, PostReplyVote, PostVote, User
from app.utils import can_upvote


class Refused(c2s_refusal.Refused):
    """A reaction the server will not carry out, nothing changed: 400 unless it says otherwise."""
    default_status = 400


def own_emoji(obj, owner: User) -> str | None:
    """The emoji of the owner's vote on a post or comment, None when they have no vote or a vote without one."""
    if isinstance(obj, Post):
        query = db.session.query(PostVote.emoji).filter_by(user_id=owner.id, post_id=obj.id)
    else:
        query = db.session.query(PostReplyVote.emoji).filter_by(user_id=owner.id, post_reply_id=obj.id)
    return query.scalar()


def _reaction(cached: dict) -> dict:
    """One entry of an item's reaction cache as a client reads it: the emoji, its count and a custom one's image. The
    cache's authors are bare user names, which name no one across servers, so they are left out."""
    entry = {'emoji': cached['token'], 'count': cached['count']}
    if (cached.get('url') or '').startswith('https://'):
        entry['icon'] = cached['url']
    return entry


def reaction_state(obj, owner: User, banned) -> dict:
    """`reactions` (the item's, most first), `reactable` (whether the owner may react, as the website's picker is
    shown only to one who may upvote) and `reacted` (the owner's own emoji, absent without one), for reader_state."""
    post = obj if isinstance(obj, Post) else obj.post
    state = {'reactions': [_reaction(cached) for cached in obj.emoji_reactions or []],
             'reactable': can_upvote(owner, post.community, banned)}
    if (mine := own_emoji(obj, owner)) is not None:
        state['reacted'] = mine
    return state


def chosen_emoji(content, owner: User) -> str:
    """The emoji a reaction's `content` names, as it is stored: one Unicode emoji, or a custom `:token:` this server
    holds an image of that the admin's filter allows, spelled as that emoji is. Anything else is refused."""
    if isinstance(content, str) and 0 < len(content) <= EMOJI_MAX_LENGTH:
        if content.startswith(':'):
            if (custom := reaction_emoji(owner, content)) is not None:
                return custom.token
        elif unicode_emoji.is_emoji(content):
            return content
    raise Refused('Not an emoji this server knows')


def _entry(emoji: Emoji) -> dict:
    """A custom emoji as the picker offers it."""
    return {'emoji': emoji.token, 'icon': emoji.url}


def picker(owner: User) -> dict:
    """The picker's document: the popular emoji, the owner's favourites in their order, the search's address, and the
    website's page where favourites are chosen (the settings' `accountPages` `emoji`, which a client need not hold)."""
    return {'popular': list(POPULAR_REACTIONS), 'favourites': [_entry(found) for found in favourite_emoji(owner.id)],
            'search': f'{reaction_emoji_url(owner)}?q={{query}}', 'favouritesPage': account_pages(owner)['emoji']}


def search(query: str) -> dict:
    """The emoji matching `query`, best first, as the website's search finds them: cut to its longest query, and
    nothing for an empty one."""
    return {'results': [_entry(found) for found in search_emoji(query.strip()[:QUERY_MAX])]}
