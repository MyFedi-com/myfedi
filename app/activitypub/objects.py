"""Small ActivityPub helpers that need no other server: the host and name in an actor's address, hashtags, boosts, and
the like, dislike and boost counts a post's object carries. Nothing here fetches, signs or creates an actor."""
from sqlalchemy import func
from typing import Tuple
from urllib.parse import urlparse

from app.extensions import db
from app.federation_urls import object_base
from app.local_only import federating_clause
from app.models import Post, PostBoost, Tag, User


def count_collection(collection_id: str, total: int) -> dict:
    """A count-only collection as embedded in an object: its id and `totalItems`, no items. Mastodon reads the inline
    `totalItems` of `likes` and `shares` without fetching.
    """
    return {'id': collection_id, 'type': 'Collection', 'totalItems': total}


def post_shares_count(post_id: int) -> int:
    """How many boosts (Announces) `post_id` has received, from PostBoost. A local-only account's boost never left
    this server, so it is not counted."""
    return (db.session.query(func.count(PostBoost.id)).join(User, User.id == PostBoost.user_id)
            .filter(PostBoost.post_id == post_id, federating_clause(User)).scalar())


def post_count_collections(post: Post) -> dict:
    """`likes`, `dislikes` and `shares` of local `post`, as post_to_page embeds them and post_count_collection_ap
    serves them. A NULL cached count is 0."""
    base = f"{object_base(post)}/post/{post.id}"
    return {'likes': count_collection(f'{base}/likes', post.up_votes or 0),
            'dislikes': count_collection(f'{base}/dislikes', post.down_votes or 0),
            'shares': count_collection(f'{base}/shares', post_shares_count(post.id))}


def find_hashtag_or_create(hashtag: str) -> Tag:
    """The tag named `hashtag`, with or without its '#', made when new; None for an empty name. A new tag is added to
    the session, not committed."""
    if hashtag is None or hashtag == '':
        return None

    hashtag = hashtag.strip()
    if hashtag[0] == '#':
        hashtag = hashtag[1:]

    existing_tag = db.session.query(Tag).filter(Tag.name == hashtag.lower()).first()
    if existing_tag:
        return existing_tag
    else:
        new_tag = Tag(name=hashtag.lower(), display_as=hashtag, post_count=1)
        db.session.add(new_tag)
        return new_tag


def host_of(url_string: str) -> str:
    """The lowercased host of a URL, without userinfo or port (RFC 3986 section 3.2), or '' when it has none or
    urlparse refuses it.

    Every string here is a peer's choice. Two failed parses both give '', so a caller comparing two hosts must refuse an
    empty one itself.
    """
    try:
        return urlparse(url_string).hostname or ''
    except ValueError:
        return ''


def extract_domain_and_actor(url_string: str):
    """(host with any port, last path segment) of an actor's URL, or ('', '') for one urlparse refuses, which callers
    read as "actor not found"."""
    if url_string.endswith('/'):  # WordPress
        url_string = url_string[:-1]
    try:
        parsed_url = urlparse(url_string)
    except ValueError:
        return '', ''

    server_domain = parsed_url.netloc

    actor = parsed_url.path.split('/')[-1]

    return server_domain, actor


def record_boost(post: Post, user: User) -> None:
    """Record that `user` boosted `post` and refresh the cache. Idempotent, as the same Announce can be redelivered
    after ACTIVITY_DEDUPE_SECONDS.
    """
    existing = db.session.query(PostBoost).filter_by(user_id=user.id, post_id=post.id).first()
    if existing:
        return
    db.session.add(PostBoost(user_id=user.id, post_id=post.id))
    db.session.commit()
    post.update_boost_cache()
    db.session.commit()


def remove_boost(post: Post, user: User) -> None:
    """Remove `user`'s boost of `post` and refresh the cache. A missing row is a successful no-op: remote instances
    re-send.
    """
    existing = db.session.query(PostBoost).filter_by(user_id=user.id, post_id=post.id).first()
    if existing is None:
        return
    db.session.delete(existing)
    db.session.commit()
    post.update_boost_cache()
    db.session.commit()


def normalise_actor_string(actor: str) -> Tuple[str, str]:
    """`name@server.tld`, with or without a leading '@', '!' or '~', as (name, server) in lower case; ('', '') for
    anything that is not exactly that shape."""
    if not actor:
        return '', ''
    actor = actor.strip()
    if actor and (actor[0] == '@' or actor[0] == '!' or actor[0] == '~'):
        actor = actor[1:]

    parts = actor.split('@')
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return '', ''
    return parts[0].lower(), parts[1].lower()
