"""The Live view of the microblogs community: new posts arrive without a reload, the way
Mastodon's Live Feeds does.

Spec: docs/superpowers/specs/2026-10-07-microblog-live-feed-design.md
"""
from datetime import timedelta

from flask import current_app, has_app_context
from sqlalchemy import desc, event, func, select
from sqlalchemy.orm import Session

from app.extensions import cache, db
from app.constants import MICROBLOGS_COMMUNITY_NAME, COMMUNITY_KIND_MICROBLOGS, POST_STATUS_REVIEWING, POST_TYPE_GALLERY, POST_TYPE_IMAGE, VISIBILITY_PUBLIC
from app.models import Community, Instance, Post, PostReply, ServerViewMember, post_stored_hooks
from app import utils
from app.storefront import hosted_instance_ids, is_local_host
from app.utils import instance_banned, utcnow

from app.discovery import MEDIA_SOFTWARE

LIVE_COMMUNITY = MICROBLOGS_COMMUNITY_NAME
LIVE_KEY_PATTERN = r'^(any|local|popular|media|microblog|community:\d+|instance:\d+)$'
# A backfilled post is old but gets a new, high id; this window keeps it out of the stream
# while still admitting a post that federated in a few minutes late.
LIVE_WINDOW = timedelta(hours=1)
LIVE_LIMIT = 40
HOME_LIVE_FILTERS = ('subscribed', 'local', 'popular', 'media', 'all')


def _software(community) -> str:
    """The community's instance software, lower-cased; '' when the instance row is missing (D1007)."""
    instance = community.instance
    return (instance.software or '').lower() if instance is not None else ''


def live_feed_key(community, from_instance=None) -> str:
    """The Live feed a community page listens on: its server view's, every local microblogs community's for one of
    them (each domain's page lists them all: spec 2026-12-09-per-domain-microblogs-design.md PM5, and live_feed_keys
    gives each of their posts `microblog`), else its own."""
    if from_instance is not None:
        return f'instance:{from_instance.id}'
    if utils.is_local_microblogs(community):
        return 'microblog'
    return f'community:{community.id}'


def is_live_community(community) -> bool:
    """A `microblogs` community that is local, or hosted on another PieFed instance."""
    if community.name != LIVE_COMMUNITY:
        return False
    return community.is_local() or _software(community) == 'piefed'


def is_local_microblogs(community) -> bool:
    """A row find_microblogging_community() returns (one per domain), marked by kind (spec §10 A15.3): the community
    server views filter."""
    return community.kind == COMMUNITY_KIND_MICROBLOGS and community.ap_id is None


def server_view_instance(host: str):
    """The Instance whose server view is /c/microblogs@<host>, else None (spec: Resolving).
    `host` is lower-cased by the caller."""
    if not host or is_local_host(host):
        return None
    # A real community always wins: a remote PieFed's own microblogs@<host> stays that community, not a view.
    if db.session.query(Community.id).filter(Community.ap_id == f'{LIVE_COMMUNITY}@{host}').first():
        return None
    instance = db.session.query(Instance).filter(func.lower(Instance.domain) == host).first()
    if instance is None or instance_banned(host):
        return None
    return instance


def microblog_server_view(actor: str):
    """The Instance a `microblogs@<host>` actor names, when it is a server view; else None."""
    name, at, host = actor.strip().lower().rpartition('@')
    if not at or name != LIVE_COMMUNITY:
        return None
    return server_view_instance(host)


def join_server_view(user_id: int, instance) -> None:
    """Record that a user joined a server view; joining twice keeps one row (spec 2026-10-13)."""
    if db.session.get(ServerViewMember, (user_id, instance.id)) is None:
        db.session.add(ServerViewMember(user_id=user_id, instance_id=instance.id))
        db.session.commit()
    cache.delete_memoized(utils.joined_server_views, user_id)


def leave_server_view(user_id: int, actor: str) -> bool:
    """Forget a user's join of `microblogs@<host>`. The host is looked up by domain alone, not
    through microblog_server_view, so a host banned since the join can still be left. False when
    `actor` names no known instance."""
    name, at, host = actor.strip().lower().rpartition('@')
    if not at or name != LIVE_COMMUNITY:
        return False
    instance = db.session.query(Instance).filter(func.lower(Instance.domain) == host).first()
    if instance is None:
        return False
    ServerViewMember.query.filter_by(user_id=user_id, instance_id=instance.id).delete()
    db.session.commit()
    cache.delete_memoized(utils.joined_server_views, user_id)
    return True


@cache.memoize(timeout=300)
def server_view_actor(instance_id: int):
    """'microblogs@<host>' for an instance with a server view, else None. Memoized: post links
    call it once per teaser."""
    instance = db.session.get(Instance, instance_id)
    if instance is None or not instance.domain:
        return None
    host = instance.domain.lower()
    return f'{LIVE_COMMUNITY}@{host}' if server_view_instance(host) is not None else None


def post_community_link(post) -> str:
    """Where a post's community link points: its author's server view for a remote microblog in
    the microblogs community, else the community itself (spec: Discovery)."""
    community = post.community
    if is_local_microblogs(community) and post.instance_id and post.instance_id not in hosted_instance_ids():
        actor = server_view_actor(post.instance_id)
        if actor:
            return actor
    return community.link()


def live_wanted(user) -> bool:
    """Signed in and not reading in the calm style, which has no Live (calm reading §8): a Live URL serves New."""
    return user.is_authenticated and getattr(user, 'reading_style', 'standard') != 'calm'


def live_available(community, user, content_type: str, page: int) -> bool:
    return live_wanted(user) and content_type == 'posts' and page == 1 and is_live_community(community)


def home_live_available(user, view_filter: str, page: int, tag: str) -> bool:
    return live_wanted(user) and view_filter in HOME_LIVE_FILTERS and page == 0 and not tag


def home_live_key(view_filter: str) -> str:
    """Subscribed includes followed authors in any community, so it wakes on every post, as All does."""
    return 'any' if view_filter in ('subscribed', 'all') else view_filter


# The sidebar's live feed box (spec 2026-11-22-sidebar-live-feed): the All tab's posts, or the Subscribed tab's
SIDEBAR_LIVE_FILTERS = ('all', 'subscribed')
SIDEBAR_LIVE_LIMIT = 10


def sidebar_live_filter(user) -> str:
    """The home tab whose posts `user`'s live feed box shows."""
    return user.sidebar_live_feed if user.sidebar_live_feed in SIDEBAR_LIVE_FILTERS else 'all'


def sidebar_live_hidden(post, user, content_filters) -> bool:
    """Whether the box leaves `post` out: a title alone cannot be blurred, so a post the teaser would filter or blur
    is not listed."""
    return bool(post.blocked_by_content_filter(content_filters, user.id)
                or (post.nsfw and user.hide_nsfw in (2, 3)) or (post.nsfl and user.hide_nsfl in (2, 3))
                or (post.from_bot and user.ignore_bots in (2, 3))
                or (post.from_reposter and user.ignore_reposters in (2, 3))
                or (post.ai_generated and user.hide_gen_ai == 3) or post.spoiler_flair())


def live_posts(posts_query, after: int) -> list:
    """Posts from `posts_query` newer than the cursor `after` (a Post.id: local ids only grow,
    unlike a peer's `published`), recent, unpinned, newest first."""
    # More than LIVE_LIMIT new posts: the newest LIVE_LIMIT come back and the cursor moves past
    # the rest (by design: show the latest).
    return posts_query.filter(Post.id > after, Post.posted_at > utcnow() - LIVE_WINDOW,
                              Post.sticky == False).order_by(desc(Post.posted_at)).limit(LIVE_LIMIT).all()


def live_feed_keys(post, community, backfill: bool) -> set:
    """The Live feeds a stored post belongs to (spec Amendment A, "Wake-up keys")."""
    if backfill or post.visibility != VISIBILITY_PUBLIC or post.status <= POST_STATUS_REVIEWING or post.deleted:
        return set()
    keys = {'any'}
    if is_live_community(community):
        keys.add(f'community:{community.id}')
    if community.kind == COMMUNITY_KIND_MICROBLOGS:
        keys.add('microblog')   # Microblog mode's Following, which its replies wake too (announce_live_replies)
    if community.instance_id in hosted_instance_ids() and community.name != LIVE_COMMUNITY:
        keys.add('local')
    if community.show_popular:
        keys.add('popular')
    if _software(community) in MEDIA_SOFTWARE or \
            post.type in (POST_TYPE_IMAGE, POST_TYPE_GALLERY) and (community.show_all or is_local_microblogs(community)):
        keys.add('media')   # the Media tab's galleries (GALLERY_SQL, spec 2026-10-30 G2)
    if is_local_microblogs(community) and post.instance_id and post.instance_id not in hosted_instance_ids():
        keys.add(f'instance:{post.instance_id}')   # its author's server view (spec 2026-10-08)
    return keys


def announce_live_post(post, community, backfill: bool) -> None:
    """Wake every open Live view this post belongs to. Payloads are empty: each viewer then
    fetches its own filtered posts, so a broadcast reveals nothing a filter would hide."""
    if not current_app.config['NOTIF_SERVER']:
        return
    keys = sorted(live_feed_keys(post, community, backfill))
    if not keys:
        return
    try:
        pipe = utils.get_redis_connection().pipeline()
        for key in keys:
            pipe.publish(f'live:{key}', '{}')
        pipe.execute()
    except Exception as exc:
        current_app.logger.warning(f'Live feed wake-up not sent: {exc}')


post_stored_hooks.append(announce_live_post)


# Replies wake Following's Live (the `microblog` feed). Seen by the session itself, whatever path made the reply, and
# told after the outermost commit, as app.mastodon.streaming.publish tells its events; a rollback forgets them.
_REPLY_WAKE = 'live_reply_wake'


@event.listens_for(Session, 'after_flush')
def _note_replies(session, flush_context):
    """The communities of the public replies this flush made, while a notification server would carry a wake-up."""
    if not (has_app_context() and current_app.config['NOTIF_SERVER']):
        return
    found = {row.community_id for row in session.new if isinstance(row, PostReply) and row.community_id
             and row.visibility == VISIBILITY_PUBLIC and not row.deleted}
    if found:
        session.info.setdefault(_REPLY_WAKE, set()).update(found)


@event.listens_for(Session, 'after_commit')
def _wake_after_commit(session):
    if session.in_nested_transaction():   # a savepoint's release is not the commit
        return
    if community_ids := session.info.pop(_REPLY_WAKE, None):
        announce_live_replies(community_ids)


@event.listens_for(Session, 'after_soft_rollback')
def _forget_replies(session, previous_transaction):
    if previous_transaction.parent is None:
        session.info.pop(_REPLY_WAKE, None)


def announce_live_replies(community_ids) -> None:
    """Wake Following's Live views when a public reply was made in a microblogs community. The payload is empty, as
    announce_live_post's: each viewer fetches their own filtered entries. The community kinds are read on a
    connection of their own: the session has just committed."""
    try:
        with db.engine.connect() as connection:
            microblog = connection.execute(
                select(Community.id).where(Community.id.in_(sorted(community_ids)),
                                           Community.kind == COMMUNITY_KIND_MICROBLOGS).limit(1)).first()
        if microblog is None:
            return
        pipe = utils.get_redis_connection().pipeline()
        pipe.publish('live:microblog', '{}')
        pipe.execute()
    except Exception as exc:
        current_app.logger.warning(f'Live feed wake-up not sent: {exc}')


SIDEBAR_SERVERS = 10


@cache.memoize(timeout=300)
def busiest_microblog_servers(community_id: int) -> list:
    """(host, posts in the last 24 h) for the servers with the most posts in the microblogs
    community, busiest first, only those with a server view (spec: Discovery)."""
    count = func.count(Post.id)
    rows = (db.session.query(func.lower(Instance.domain), count)
            .join(Instance, Instance.id == Post.instance_id)
            .filter(Post.community_id == community_id, Post.instance_id.not_in(hosted_instance_ids()), Post.deleted == False,
                    Post.posted_at > utcnow() - timedelta(hours=24))
            .group_by(func.lower(Instance.domain))
            .order_by(count.desc(), func.lower(Instance.domain))
            .limit(SIDEBAR_SERVERS * 2)      # headroom for hosts that have no view
            .all())
    return [(host, posts) for host, posts in rows if server_view_instance(host) is not None][:SIDEBAR_SERVERS]
