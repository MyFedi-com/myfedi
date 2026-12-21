"""Finding hashtags and servers to follow in Microblog mode (spec 2026-12-12-tag-and-server-discovery-design.md).

- servers: the servers with a server view (/c/microblogs@<host>) worth suggesting to the viewer, TD2's order: the
  servers of people the viewer follows first, by how many of them live there, then the servers most active in the
  past week, by distinct authors of the microblog posts the viewer may list. None local, banned, blocked by the viewer
  or already joined, and none whose microblogs@<host> is a real community.
- trending_tags: the week's trending hashtags (app.reads.trends), microblog posts counted, less the ones the viewer
  follows.
- followed_tags: the hashtags the viewer follows, most recently followed first.

The side column's reads are memoized for SIDE_CACHE seconds per viewer as plain ids; what the viewer joins or follows
in the meantime is left out when the ids are read back, so a button never offers what is done."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import desc, func

from app.extensions import cache, db
from app.community.live import server_view_instance
from app.models import FollowedTag, Instance, Post, Tag, User, utcnow
from app.reads import timeline, trends
from app.reads.viewer import Restrictions
from app.utils import joined_server_views

SIDE_SHOWN = 5          # TD3: each discovery card shows this many
SIDE_CACHE = 600        # seconds, as the classic sidebar's hashtags_recent
SIDE_POOL = 25          # ids kept per viewer, so what they follow or join meanwhile can drop out and leave SIDE_SHOWN
TRENDING_PAGE = 20      # the tags directory's trending section: Mastodon's most trending hashtags in one page
SERVERS_PAGE = 100      # /timeline/servers, as /tags


def _followed_people_servers(viewer: User) -> list[int]:
    """The instances of the people the viewer follows, by how many of them live there, then by id."""
    people = timeline.followed_ids(viewer.id)
    if not people:
        return []
    rows = db.session.query(User.instance_id, func.count(User.id).label('people')) \
        .filter(User.id.in_(people), User.instance_id.is_not(None)) \
        .group_by(User.instance_id).order_by(desc('people'), User.instance_id).all()
    return [row.instance_id for row in rows]


def _active_servers(viewer: User | None) -> list[int]:
    """The instances whose people wrote the week's microblog posts the viewer may list, by distinct authors, then by
    posts, then by id."""
    posts = timeline._public_posts(viewer, False)
    if posts is None:
        return []
    since = utcnow() - timedelta(days=trends.WINDOW_DAYS)
    rows = posts.filter(Post.posted_at > since, Post.instance_id.is_not(None)).order_by(None) \
        .with_entities(Post.instance_id, func.count(func.distinct(Post.user_id)).label('people'),
                       func.count(Post.id).label('posts')) \
        .group_by(Post.instance_id).order_by(desc('people'), desc('posts'), Post.instance_id).all()
    return [row.instance_id for row in rows]


def _candidates(viewer: User | None) -> list[int]:
    """TD2's order, each instance once (its first place), before the per-instance checks."""
    ranked = (_followed_people_servers(viewer) if viewer else []) + _active_servers(viewer)
    return list(dict.fromkeys(ranked))


def _suggestable(viewer: User | None, instance_ids: list[int], wanted: int) -> list[int]:
    """The first `wanted` of `instance_ids` that have a server view and that the viewer has neither blocked nor
    joined, in order."""
    if not instance_ids or wanted <= 0:
        return []
    skip = set()
    if viewer:
        skip = set(Restrictions(viewer.id).blocked_instance_ids) | joined_server_views(viewer.id)
    domains = dict(db.session.query(Instance.id, Instance.domain).filter(Instance.id.in_(instance_ids)))
    found = []
    for instance_id in instance_ids:
        domain = domains.get(instance_id)
        if instance_id in skip or not domain:
            continue
        if server_view_instance(domain.lower()) is not None:
            found.append(instance_id)
            if len(found) == wanted:
                break
    return found


def _instances(instance_ids: list[int]) -> list[Instance]:
    by_id = {instance.id: instance for instance in Instance.query.filter(Instance.id.in_(instance_ids))} \
        if instance_ids else {}
    return [by_id[instance_id] for instance_id in instance_ids if instance_id in by_id]


def servers(viewer: User | None, offset: int, limit: int) -> tuple[list[Instance], bool]:
    """A page of the servers to suggest, and whether there is another."""
    found = _suggestable(viewer, _candidates(viewer), offset + limit + 1)
    return _instances(found[offset:offset + limit]), len(found) > offset + limit


@cache.memoize(timeout=SIDE_CACHE)
def _side_server_ids(viewer_id: int | None) -> list[int]:
    viewer = db.session.get(User, viewer_id) if viewer_id else None
    return _suggestable(viewer, _candidates(viewer), SIDE_POOL)


def side_servers(viewer: User | None) -> list[Instance]:
    """The side column's Servers to explore: SIDE_SHOWN of them, none joined since they were found."""
    joined = joined_server_views(viewer.id) if viewer else set()
    return _instances([instance_id for instance_id in _side_server_ids(viewer.id if viewer else None)
                       if instance_id not in joined][:SIDE_SHOWN])


def followed_tag_ids_set(viewer: User | None) -> set[int]:
    return set(db.session.scalars(db.select(FollowedTag.tag_id).where(FollowedTag.user_id == viewer.id))) \
        if viewer else set()


def trending_tags(viewer: User | None, offset: int, limit: int) -> list[Tag]:
    """The week's trending hashtags less the viewer's followed ones."""
    followed = followed_tag_ids_set(viewer)
    return [tag for tag, _history in trends.tags(viewer, offset, limit + len(followed), microblogs=True)
            if tag.id not in followed][:limit]


@cache.memoize(timeout=SIDE_CACHE)
def _side_tag_ids(viewer_id: int | None) -> list[int]:
    viewer = db.session.get(User, viewer_id) if viewer_id else None
    return [tag.id for tag, _history in trends.tags(viewer, 0, SIDE_POOL, microblogs=True)]


def side_trending_tags(viewer: User | None) -> list[Tag]:
    """The side column's Trending hashtags: SIDE_SHOWN of them, none the viewer follows or an admin banned since."""
    followed = followed_tag_ids_set(viewer)
    ids = [tag_id for tag_id in _side_tag_ids(viewer.id if viewer else None) if tag_id not in followed]
    by_id = {tag.id: tag for tag in Tag.query.filter(Tag.id.in_(ids), Tag.banned.is_(False))} if ids else {}
    return [by_id[tag_id] for tag_id in ids if tag_id in by_id][:SIDE_SHOWN]


def followed_tags(viewer: User, limit: int | None = None) -> list[Tag]:
    """The hashtags the viewer follows that are not banned, most recently followed first, then by name."""
    query = Tag.query.join(FollowedTag, FollowedTag.tag_id == Tag.id) \
        .filter(FollowedTag.user_id == viewer.id, Tag.banned.is_(False)) \
        .order_by(desc(FollowedTag.created_at), Tag.name)
    return (query.limit(limit) if limit else query).all()
