"""A person's featured hashtags and featured accounts over ActivityPub, both ways.

Outbound, a local person's actor names two collections, Mastodon's `featuredTags` (Hashtag objects) and `endorsements`
(actor ids), served whole. A banned hashtag, or an account another server may not see, is left out.

Inbound, a remote actor's two collections are read when its profile is refreshed. Each URL must be on the actor's own
origin, fetches are capped (fetch_object_capped), and no more items are read than this server keeps. Nothing named in
them is fetched or created: only hashtags and accounts already stored here are kept.
"""
from urllib.parse import urlsplit

from flask import current_app

from app.extensions import db
from app.federation_urls import owner_domain
from app.local_only import federating_clause, without_hidden_here
from app.models import Endorsement, FeaturedTag, Tag, User
from app.shared import featured
from app.storefront import domain_base_url
from app.activitypub.actor_lookup import find_actor_by_url
from app.activitypub.fetch import fetch_object_capped

TAGS_COLLECTION = 'featured_tags'
ENDORSEMENTS_COLLECTION = 'endorsements'
MAX_TAG_NAME = 256
# Mastodon's terms for the two (its context map's `featuredTags`, `toot:endorsements` for the other)
FEATURED_CONTEXT_TERMS = {'toot': 'http://joinmastodon.org/ns#', 'Hashtag': 'as:Hashtag',
                          'featuredTags': {'@id': 'toot:featuredTags', '@type': '@id'},
                          'endorsements': {'@id': 'toot:endorsements', '@type': '@id'}}


def collection_url(user: User, collection: str) -> str:
    """The address of one of `user`'s two collections (TAGS_COLLECTION or ENDORSEMENTS_COLLECTION)."""
    return f"{user.public_url()}/{collection}"


def featured_tag_items(user: User) -> list[dict]:
    """`user`'s featured hashtags as Mastodon's Hashtag objects, each linking this site's page of the tag."""
    base = domain_base_url(owner_domain(user))
    tags = [db.session.get(Tag, row.tag_id) for row in featured.featured_tags_of(user.id)]
    return [{'type': 'Hashtag', 'href': f'{base}/tag/{tag.name}', 'name': f'#{tag.display_as or tag.name}'}
            for tag in tags]


def endorsement_items(user: User) -> list[str]:
    """The actor ids of the accounts `user` features and still follows, none another server may not see."""
    query = User.query.filter(User.id.in_(featured.endorsed_ids(user.id)), User.banned.is_(False),
                              User.deleted.is_(False), federating_clause(User))
    return [target.public_url() for target in without_hidden_here(query, User, False).order_by(User.id)]


def origin_of(url) -> tuple | None:
    """(scheme, host, port) of an http(s) URL, the port made explicit; None for anything else."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        return None
    return parts.scheme, parts.hostname.lower(), port or (443 if parts.scheme == 'https' else 80)


def _fetch(url: str):
    """The JSON object at `url`, by the capped fetch, or None."""
    document = fetch_object_capped(url)[0]
    return document if isinstance(document, dict) else None


def _page_items(page) -> list | None:
    """The items a collection or one of its pages holds inline, or None when it holds none as a list."""
    items = page.get('orderedItems', page.get('items'))
    return items if isinstance(items, list) else None


def collection_items(url, origin: tuple) -> list | None:
    """The items of the collection at `url` (its own, else its `first` page's), or None when it cannot be read or is
    not on `origin`. A `first` page given by URL is fetched only on the same origin, and no further page is."""
    if origin is None or origin_of(url) != origin:
        return None
    collection = _fetch(url.strip())
    if collection is None:
        return None
    items = _page_items(collection)
    if items is not None:
        return items
    first = collection.get('first')
    if isinstance(first, dict):
        return _page_items(first)
    if origin_of(first) == origin:
        page = _fetch(first.strip())
        return _page_items(page) if page is not None else None
    return None


def _tag_names(items: list) -> list[str]:
    """The hashtag names in a peer's items, normalised as stored tags are, each once; only the first MAX_FEATURED_TAGS
    items are read."""
    names = []
    for item in items[:featured.MAX_FEATURED_TAGS]:
        if isinstance(item, dict) and item.get('type') == 'Hashtag' and isinstance(item.get('name'), str):
            name = item['name'].strip().lstrip('#').strip().lower()
            if name and len(name) <= MAX_TAG_NAME and name not in names:
                names.append(name)
    return names


def keep_featured_tags(user: User, items: list) -> None:
    """`user`'s featured hashtags become the known, unbanned ones of `items`."""
    names = _tag_names(items)
    wanted = [tag_id for tag_id, in db.session.query(Tag.id).filter(Tag.name.in_(names), Tag.banned.is_(False))] \
        if names else []
    FeaturedTag.query.filter(FeaturedTag.user_id == user.id, FeaturedTag.tag_id.not_in(wanted)).delete(
        synchronize_session=False)
    held = {tag_id for tag_id, in db.session.query(FeaturedTag.tag_id).filter(FeaturedTag.user_id == user.id)}
    db.session.add_all(FeaturedTag(user_id=user.id, tag_id=tag_id) for tag_id in wanted if tag_id not in held)
    db.session.commit()


def _endorsed_targets(user: User, items: list) -> list[int]:
    """The ids of the people `items` names who are stored here, each once, `user` left out; only the first
    MAX_ENDORSEMENTS items are read."""
    found = []
    for item in items[:featured.MAX_ENDORSEMENTS]:
        url = item.get('id') if isinstance(item, dict) else item
        if not isinstance(url, str) or origin_of(url) is None:
            continue
        target = find_actor_by_url(url)   # held here already, or nobody: never fetched
        if isinstance(target, User) and target.id != user.id and not target.deleted and target.id not in found:
            found.append(target.id)
    return found


def keep_endorsements(user: User, items: list) -> None:
    """`user`'s featured accounts become those of `items` that this server already holds."""
    wanted = _endorsed_targets(user, items)
    Endorsement.query.filter(Endorsement.user_id == user.id, Endorsement.target_id.not_in(wanted)).delete(
        synchronize_session=False)
    held = {target_id for target_id, in db.session.query(Endorsement.target_id).filter(Endorsement.user_id == user.id)}
    db.session.add_all(Endorsement(user_id=user.id, target_id=target_id) for target_id in wanted
                       if target_id not in held)
    db.session.commit()


def read_remote_collections(user: User, actor_json: dict) -> None:
    """Keep what remote `user`'s actor document says they feature. A collection not named clears what was kept; one
    that cannot be read, or is on another origin, leaves it. A failure is logged, never raised, so the profile's
    refresh goes on.
    """
    if user.is_local():
        return
    origin = origin_of(user.ap_profile_id)
    for key, keep in (('featuredTags', keep_featured_tags), ('endorsements', keep_endorsements)):
        try:
            if key not in actor_json:
                keep(user, [])
                continue
            items = collection_items(actor_json[key], origin)
            if items is not None:
                keep(user, items)
        except Exception as error:
            db.session.rollback()
            current_app.logger.warning(f'could not read the {key} of {user.ap_profile_id}: {error}')
