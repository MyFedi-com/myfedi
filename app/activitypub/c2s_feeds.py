"""Feeds and topics in the C2S API (docs/superpowers/specs/2026-12-26-c2s-feeds-topics-design.md): the owner's lists of
feeds, the topic tree, and the writes the outbox hands over (subscribing, making, editing, deleting and filling a feed).
A leaf module: the routes render what it finds, and the outbox (app.activitypub.c2s) calls its writes."""
from __future__ import annotations

from sqlalchemy import func, not_

import app.shared.feed as shared_feed
from app.activitypub import c2s_refusal
from app.constants import SRC_API
from app.extensions import db
from app.feed_domains import feed_view_domain, feeds_on_domain_clause
from app.local_names import actor_handle
from app.local_only import found_here, hidden_here_clause
from app.models import Community, Feed, FeedItem, FeedMember, Topic, User
from app.utils import Authorised, feed_readable_by, topic_tree

_PG_INT_MAX = 2147483647
TITLE_MAX = 256     # feed.title's width
ADDRESS_MAX = 50    # the website's edit form, and feed_machine_name's cap


def _keyset_page(query, after: int | None, size: int) -> tuple[list[Feed], int | None, bool]:
    """One page of `query`'s feeds by title (case ignored) then id, after the feed `after` names."""
    title = func.lower(Feed.title)
    cursor = query.filter(Feed.id == after).first() if after is not None else None
    if cursor is not None:
        at = (cursor.title or '').lower()
        query = query.filter((title > at) | ((title == at) & (Feed.id > cursor.id)))
    rows = query.order_by(title, Feed.id).limit(size + 1).all()
    return rows[:size], cursor.id if cursor is not None else None, len(rows) > size


def own_feeds_page(user: User, after: int | None, size: int) -> tuple[list[Feed], int | None, bool]:
    """For the `feeds` collection: the feeds the owner made or subscribed to (a membership they are not banned from),
    never one this storefront hides."""
    member_of = db.session.query(FeedMember.feed_id).filter(FeedMember.user_id == user.id,
                                                            FeedMember.is_banned.isnot(True))
    query = Feed.query.filter((Feed.user_id == user.id) | Feed.id.in_(member_of),
                              not_(hidden_here_clause(Feed, True)))
    return _keyset_page(query, after, size)


def feed_directory_page(user: User, after: int | None, size: int) -> tuple[list[Feed], int | None, bool]:
    """For the `feedDirectory` collection: the feeds the website's feed list shows the owner (`feed_tree_public` for the
    owner's domain, signed in): public ones of that domain and remote ones, never one this storefront hides."""
    query = Feed.query.filter(Feed.public.is_(True), not_(hidden_here_clause(Feed, True)),
                              feeds_on_domain_clause(feed_view_domain(user)))
    return _keyset_page(query, after, size)


def seen_feed(user: User, feed_id: int) -> Feed | None:
    """The feed `feed_id` when the owner may read it (`feed_readable_by`), else None, which the route answers 404."""
    feed = found_here(Feed, feed_id) if 0 < feed_id <= _PG_INT_MAX else None
    return feed if feed is not None and feed_readable_by(feed, user.id) else None


def is_subscribed(user: User, feed: Feed) -> bool:
    """A feed's `subscribed`: a membership of it the owner is not banned from (its maker is a member too)."""
    return db.session.query(FeedMember.id).filter(FeedMember.user_id == user.id, FeedMember.feed_id == feed.id,
                                                  FeedMember.is_banned.isnot(True)).first() is not None


def feed_community_ids(feed: Feed) -> list[int]:
    """The ids of the communities in `feed`, for its `items`. The caller must keep only those the owner may see."""
    return [row.community_id for row in FeedItem.query.filter_by(feed_id=feed.id).order_by(FeedItem.id)]


def topics() -> list[dict]:
    """The topic tree, each node `{'topic': Topic, 'children': [...]}`, by name."""
    return topic_tree()


def seen_topic(topic_id: int) -> Topic | None:
    """The topic `topic_id`, or None, which the route answers 404."""
    return db.session.get(Topic, topic_id) if 0 < topic_id <= _PG_INT_MAX else None


class Refused(c2s_refusal.Refused):
    """A feed write the server will not carry out: 400 unless it says otherwise."""
    default_status = 400


def subscribe(feed: Feed, owner: User) -> None:
    """The owner subscribes as the website's Subscribe does (`join_feed`); a second Follow changes nothing."""
    if not is_subscribed(owner, feed):
        shared_feed.join_feed(feed.link(), owner.id, SRC_API)


def unsubscribe(feed: Feed, auth: Authorised) -> None:
    """The Undo of the Follow (`leave_feed`: one not subscribed changes nothing; its maker is refused)."""
    shared_feed.leave_feed(feed, SRC_API, auth)


def _text(obj: dict, name: str, most: int | None = None) -> str | None:
    """The text field `name` of a `Feed` object, None when absent; refused when it is not text or longer than `most`."""
    value = obj.get(name)
    if value is not None and not isinstance(value, str):
        raise Refused(f'{name} must be text')
    if value is not None and most is not None and len(value) > most:
        raise Refused(f'{name} is longer than {most} characters')
    return value


def _flag(obj: dict, name: str) -> bool | None:
    """The boolean field `name` of a `Feed` object, None when absent; refused when it is anything but true or false."""
    value = obj.get(name)
    if value is not None and not isinstance(value, bool):
        raise Refused(f'{name} must be true or false')
    return value


def _description(obj: dict) -> str | None:
    """The description, as Markdown: `source.content` when the object carries one, else `summary` as given."""
    source = obj.get('source')
    if isinstance(source, dict) and isinstance(source.get('content'), str):
        return source['content']
    return _text(obj, 'summary')


def _handles(communities: list[Community]) -> str:
    """The communities as the shared code reads them: one handle a line, each on its own domain."""
    return '\n'.join(actor_handle(community) for community in communities)


def _input(obj: dict, feed: Feed | None, communities: list[Community] | None) -> dict:
    """The shared code's API input for a Create (`feed` None) or an Update of `feed`, from the `Feed` object: a field
    the object leaves out takes the feed's value, or the website's default when making one."""
    title, address = _text(obj, 'name', TITLE_MAX), _text(obj, 'preferredUsername', ADDRESS_MAX)
    description = _description(obj)
    public, nsfw, nsfl = _flag(obj, 'public'), _flag(obj, 'sensitive'), _flag(obj, 'nsfl')
    if feed is None:
        if not title or not title.strip():
            raise Refused('A feed needs a title')
        if not communities:
            raise Refused('A feed needs a community')
        return {'url': address or title, 'title': title, 'public': True if public is None else public,
                'description': description or '', 'icon_url': None, 'banner_url': None, 'nsfw': bool(nsfw),
                'nsfl': bool(nsfl), 'communities': _handles(communities), 'is_instance_feed': False,
                'show_child_posts': False, 'parent_feed_id': None}
    if title is not None and not title.strip():
        raise Refused('A feed needs a title')
    if communities is not None and not communities:
        raise Refused('A feed needs a community')
    kept = Community.query.filter(Community.id.in_(feed_community_ids(feed))).all()
    return {'url': address or feed.name, 'title': title or feed.title,
            'public': feed.public if public is None else public,
            'description': (feed.description or '') if description is None else description,
            'icon_url': feed.icon.source_url if feed.icon_id else None,
            'banner_url': feed.image.source_url if feed.image_id else None,
            'nsfw': feed.nsfw if nsfw is None else nsfw, 'nsfl': feed.nsfl if nsfl is None else nsfl,
            'communities': _handles(communities if communities is not None else kept),
            'is_instance_feed': feed.is_instance_feed, 'show_child_posts': feed.show_posts_in_children,
            'parent_feed_id': feed.parent_feed_id}


def _shared(call):
    """Runs a shared feed write. Its refusal, a plain Exception with the reason as the alpha API reads it, answers 400
    with nothing kept; any other error goes on to the outbox's `failure`, a logged 500 that names nothing."""
    try:
        return call()
    except Exception as error:
        if type(error) is not Exception:
            raise
        db.session.rollback()
        raise Refused(str(error)) from error


def make(obj: dict, owner: User, communities: list[Community], auth: Authorised) -> Feed:
    """A feed made through `make_feed`, as the website's and the alpha API's."""
    data = _input(obj, None, communities)
    return _shared(lambda: shared_feed.make_feed(data, SRC_API, auth))


def edit(obj: dict, feed: Feed, owner: User, communities: list[Community] | None, auth: Authorised) -> Feed:
    """The fields the object names change, through `edit_feed`; a feed the owner may not edit (may_edit_feed) is
    refused."""
    if not shared_feed.may_edit_feed(feed, owner.id):
        raise Refused('This action is not allowed', 403)
    data = _input(obj, feed, communities)
    _shared(lambda: shared_feed.edit_feed(data, feed, SRC_API, auth))
    return feed


def delete(feed: Feed, owner: User, auth: Authorised) -> None:
    """The owner's own feed deleted through `delete_feed`, subscribers elsewhere told."""
    if feed.user_id != owner.id:
        raise Refused('This action is not allowed', 403)
    shared_feed.delete_feed(feed.id, SRC_API, auth)


def fill(feed: Feed, community: Community, owner: User, add: bool) -> None:
    """`community` put into or taken out of a feed the owner may edit (may_edit_feed; another is refused); already in
    (or not in), nothing changes."""
    if not shared_feed.may_edit_feed(feed, owner.id):
        raise Refused('This action is not allowed', 403)
    held = FeedItem.query.filter_by(feed_id=feed.id, community_id=community.id).first() is not None
    if add and not held:
        shared_feed._feed_add_community(community.id, 0, feed.id, owner.id)
    elif not add and held:
        shared_feed._feed_remove_community(community.id, feed.id)
