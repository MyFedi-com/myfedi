"""A person's featured hashtags and featured accounts (ruling R7) over ActivityPub, both ways.

Outbound, a local person's actor names two collections, Mastodon's `featuredTags` (Hashtag objects) and
`endorsements` (the actor ids of the accounts they feature), served whole: there are at most 10 and 100 of them
(app.shared.featured). Neither names anything a logged-out visitor could not see: a banned hashtag is left out, and
so is an account that is banned, deleted, local-only or otherwise hidden from another server.

Inbound, a remote actor's two collections are read when its profile is refreshed, and kept in the same tables a local
person's are. The fetches are bounded: each collection URL, and the one `first` page a collection may point to, must
be on the actor's own origin (scheme, host and port), so a remote actor can never make this server fetch another
one; each fetch is fetch_object_capped's (at most OBJECT_MAX_BYTES, a deadline, no redirects); and no more items are
read than this server keeps (MAX_FEATURED_TAGS, MAX_ENDORSEMENTS). Nothing named in them is fetched or created: a
hashtag is kept only if PieFed already knows it and has not banned it, an account only if PieFed already holds it.
A collection the actor no longer names clears what was kept; one that cannot be read leaves it as it was."""
from urllib.parse import urlsplit

from flask import current_app

from app.extensions import db
from app.federation_urls import owner_domain
from app.local_only import federating_clause, without_hidden_here
from app.models import Endorsement, FeaturedTag, Tag, User
from app.shared import featured
from app.storefront import domain_base_url
import app.activitypub.actor as activitypub_actor   # the module: app.activitypub.util imports this one
import app.activitypub.util as activitypub_util     # likewise

TAGS_COLLECTION = 'featured_tags'
ENDORSEMENTS_COLLECTION = 'endorsements'
MAX_TAG_NAME = 256
# Mastodon's terms for the two (its context map's `featuredTags`, `toot:endorsements` for the other)
FEATURED_CONTEXT_TERMS = {'toot': 'http://joinmastodon.org/ns#', 'Hashtag': 'as:Hashtag',
                          'featuredTags': {'@id': 'toot:featuredTags', '@type': '@id'},
                          'endorsements': {'@id': 'toot:endorsements', '@type': '@id'}}


# outbound -----------------------------------------------------------------------------------------------------------

def collection_url(user: User, collection: str) -> str:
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


# inbound ------------------------------------------------------------------------------------------------------------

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
    document = activitypub_util.fetch_object_capped(url)[0]
    return document if isinstance(document, dict) else None


def _page_items(page) -> list | None:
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
    found = []
    for item in items[:featured.MAX_ENDORSEMENTS]:
        url = item.get('id') if isinstance(item, dict) else item
        if not isinstance(url, str) or origin_of(url) is None:
            continue
        target = activitypub_actor.find_actor_by_url(url)   # held here already, or nobody: never fetched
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
    """Keep what remote `user`'s actor document says they feature. A collection not named clears what was kept, one
    that cannot be read (or is on another origin) leaves it. A failure is logged, never raised: it must not cost the
    rest of the profile's refresh."""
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
