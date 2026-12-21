"""What is trending: the posts, hashtags and links of the past week that the most people took up, computed from the
posts anyone may read here (owner instruction 2026-11-30: Mastodon's `trends` and its admin `trends`).

Every count starts from one listing: the week's posts as the All listing shows them to the person asking (every
community they may read, nothing hidden here, their blocks and filters; `app.reads.posts`), so a trend never names a
post, tag or link that person could not open. Nothing is reviewed: PieFed has no trend review, so every trend is
shown, and an admin bans a hashtag (Tag.banned) to keep it off the list.

- statuses: the week's posts by score;
- tags: the hashtags carried by the most distinct authors of the week's posts, then by most uses;
- links: the URLs posted by the most distinct authors in the week, then by most posts."""
import calendar
from datetime import timedelta

from sqlalchemy import Date, cast, desc, func

from app.extensions import db
from app.microblog_feed import local_microblogs_ids
from app.models import Post, Tag, User, post_tag, utcnow
from app.reads.posts import KEYSET_PAGES, Listing, post_listing
from app.reads.viewer import Restrictions

WINDOW_DAYS = 7


def _week(viewer: User | None):
    """The week's posts the viewer may read, by score (a query of Post)."""
    return post_listing(viewer, Restrictions(viewer.id if viewer else None),
                        Listing(type='All', sort='TopWeek', ignore_sticky=True), KEYSET_PAGES).posts


def statuses(viewer: User | None, offset: int, limit: int) -> list[Post]:
    return _week(viewer).offset(offset).limit(limit).all()


def _week_ids(viewer: User | None, microblogs: bool = False):
    """The week's post ids the viewer may read; `microblogs`: every local microblogs community's too, which All leaves
    out (Microblog mode's trending hashtags, spec 2026-12-12-tag-and-server-discovery-design.md)."""
    ids = _week(viewer).order_by(None).with_entities(Post.id.label('id'))
    if microblogs and (community_ids := local_microblogs_ids()):
        notes = post_listing(viewer, Restrictions(viewer.id if viewer else None),
                             Listing(sort='TopWeek', community_ids=community_ids, ignore_sticky=True),
                             KEYSET_PAGES).posts.order_by(None).with_entities(Post.id.label('id'))
        ids = ids.union(notes)
    return ids.subquery()


def _days() -> list:
    today = utcnow().date()
    return [today - timedelta(days=back) for back in range(WINDOW_DAYS)]


def tags(viewer: User | None, offset: int, limit: int, microblogs: bool = False) -> list[tuple[Tag, list[dict]]]:
    """The trending hashtags, each with its history: a day each, newest first, of uses and distinct authors.
    `microblogs`: counting the microblog posts too (see _week_ids)."""
    ids = _week_ids(viewer, microblogs)
    ranked = db.session.query(post_tag.c.tag_id, func.count(func.distinct(Post.user_id)).label('people'),
                              func.count(Post.id).label('uses')) \
        .join(Post, Post.id == post_tag.c.post_id).filter(post_tag.c.post_id.in_(db.session.query(ids.c.id))) \
        .join(Tag, Tag.id == post_tag.c.tag_id).filter(Tag.banned.is_(False)) \
        .group_by(post_tag.c.tag_id).order_by(desc('people'), desc('uses'), post_tag.c.tag_id) \
        .offset(offset).limit(limit).all()
    if not ranked:
        return []
    tag_ids = [row.tag_id for row in ranked]
    daily = db.session.query(post_tag.c.tag_id, cast(Post.posted_at, Date).label('day'),
                             func.count(Post.id), func.count(func.distinct(Post.user_id))) \
        .join(Post, Post.id == post_tag.c.post_id) \
        .filter(post_tag.c.post_id.in_(db.session.query(ids.c.id)), post_tag.c.tag_id.in_(tag_ids)) \
        .group_by(post_tag.c.tag_id, 'day').all()
    by_tag = {}
    for tag_id, day, uses, people in daily:
        by_tag.setdefault(tag_id, {})[day] = (uses, people)
    found = {tag.id: tag for tag in Tag.query.filter(Tag.id.in_(tag_ids))}
    return [(found[tag_id], history(by_tag.get(tag_id, {}))) for tag_id in tag_ids]


def history(counts: dict) -> list[dict]:
    """Mastodon's history: one entry a day for the past week, newest first; `counts` maps a day to (uses, accounts)."""
    entries = []
    for day in _days():
        uses, people = counts.get(day, (0, 0))
        entries.append({'day': str(calendar.timegm(day.timetuple())), 'uses': str(uses), 'accounts': str(people)})
    return entries


def links(viewer: User | None, offset: int, limit: int) -> list[tuple[str, Post, list[dict]]]:
    """The trending links: each URL, the newest post linking it (its card), and its history."""
    ids = _week_ids(viewer)
    ranked = db.session.query(Post.url, func.count(func.distinct(Post.user_id)).label('people'),
                              func.count(Post.id).label('uses'), func.max(Post.id).label('newest')) \
        .filter(Post.id.in_(db.session.query(ids.c.id)), Post.url.isnot(None), Post.url != '') \
        .group_by(Post.url).order_by(desc('people'), desc('uses'), Post.url).offset(offset).limit(limit).all()
    if not ranked:
        return []
    urls = [row.url for row in ranked]
    daily = db.session.query(Post.url, cast(Post.posted_at, Date).label('day'), func.count(Post.id),
                             func.count(func.distinct(Post.user_id))) \
        .filter(Post.id.in_(db.session.query(ids.c.id)), Post.url.in_(urls)).group_by(Post.url, 'day').all()
    by_url = {}
    for url, day, uses, people in daily:
        by_url.setdefault(url, {})[day] = (uses, people)
    newest = {post.id: post for post in Post.query.filter(Post.id.in_([row.newest for row in ranked]))}
    return [(row.url, newest[row.newest], history(by_url.get(row.url, {}))) for row in ranked]


def tagged(viewer: User | None, tag_name: str):
    """Every post carrying `tag_name` the viewer may read, at any time (a query of Post, unordered): the admin
    dashboard's tag measures count these."""
    return post_listing(viewer, Restrictions(viewer.id if viewer else None),
                        Listing(type='All', sort='New', tag=tag_name.lower(), ignore_sticky=True),
                        KEYSET_PAGES).posts.order_by(None)
