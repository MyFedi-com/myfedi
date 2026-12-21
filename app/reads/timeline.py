"""Microblog mode's timelines (modern UI plan P2 task 2; spec §4.1, §4.2): Following, Local and Federated, the quiet
friends lane, self-thread lengths and a reply's ancestors. Built on the shared reads (`post_listing`, `comment_listing`)
so every block, visibility rule and content filter holds as it does for the Mastodon home timeline and the alpha API.

A timeline is a list of entries, newest first: a post, a reply (a conversation the viewer's people are in), or a boost.
Each source is ordered by (time, kind, row id) and cut at the cursor; the page is the top of the sources merged, which
is exact, as in app.mastodon.paging. Replies to one post on a page fold into one entry (idea 6)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import and_, case, desc, exists, func, or_, select
from sqlalchemy.orm import aliased

from app.extensions import db
from app.constants import COMMUNITY_KIND_MICROBLOGS
from app.microblog_feed import feed_posts_clause, feed_replies_clause, local_microblogs_ids
from app.models import Community, Post, PostBoost, PostReply, Tag, User, UserFollower, post_tag, utcnow
from app.reads.posts import KEYSET_PAGES, Listing, post_listing
from app.reads.replies import CommentListing, comment_listing
from app.reads.viewer import Restrictions
from app.storefront import local_feed_instance_ids
from app.local_only import hidden_here
from app.mastodon.readable import readable
from app.visibility import can_view, visible_to_clause
from app.shared import featured
from app.shared.user import muted_ids

PAGE = 20
KINDS = {'post': 0, 'reply': 1, 'boost': 2}
EPOCH = datetime(1970, 1, 1)
_MAX_MICROS = 2 ** 62
_PG_INT_MAX = 2 ** 31 - 1
QUIET_POSTS = 3          # at most this many posts in QUIET_WINDOW is quiet
QUIET_WINDOW = timedelta(days=30)
QUIET_SINCE = timedelta(days=180)   # and at least one post this recently: someone who left is not a quiet friend
QUIET_SHOWN = 5


@dataclass
class Entry:
    kind: str                       # 'post', 'reply' or 'boost'
    at: datetime                    # when it reached the timeline: posted, replied or boosted
    row_id: int                     # the post's, the reply's or the boost's id
    post: Post
    reply: PostReply | None = None
    booster: User | None = None
    tag: Tag | None = None          # a post Following shows for a hashtag the viewer follows (TD1): the hashtag
    more: list = field(default_factory=list)   # other replies from the viewer's people, folded into this entry

    @property
    def key(self) -> tuple:
        return self.at, KINDS[self.kind], self.row_id

    @property
    def cursor(self) -> str:
        return f'{(self.at - EPOCH) // timedelta(microseconds=1)}.{KINDS[self.kind]}.{self.row_id}'


@dataclass
class Timeline:
    entries: list[Entry]
    older: str | None       # the cursor of the next, older page; None at the end


def parse_cursor(raw: str | None) -> tuple | None:
    """A cursor from the address bar: '<microseconds>.<kind>.<id>', digits only and within range, else None (the
    newest page). It is the browser's to send, so nothing in it is trusted."""
    parts = (raw or '').split('.')
    if len(parts) != 3 or not all(part.isascii() and part.isdigit() and len(part) < 20 for part in parts):
        return None
    micros, kind, row_id = (int(part) for part in parts)
    if micros > _MAX_MICROS or kind not in KINDS.values() or not 0 < row_id <= _PG_INT_MAX:
        return None
    return EPOCH + timedelta(microseconds=micros), kind, row_id


def _before(column, id_column, kind: int, at: tuple):
    """The rows of one source older than the cursor `at`, in (time, kind, id) order."""
    when, at_kind, row_id = at
    if kind < at_kind:
        return column <= when
    if kind > at_kind:
        return column < when
    return or_(column < when, and_(column == when, id_column < row_id))


def _cut(query, column, id_column, kind: int, before, limit: int):
    if before is not None:
        query = query.filter(_before(column, id_column, kind, before))
    return query.order_by(None).order_by(desc(column), desc(id_column)).limit(limit)


def followed_ids(user_id: int) -> tuple[int, ...]:
    """The people `user_id` follows (accepted follows only)."""
    rows = db.session.query(UserFollower.remote_user_id).filter(UserFollower.local_user_id == user_id,
                                                                UserFollower.is_inward.is_(False),
                                                                UserFollower.is_accepted.is_(True))
    return tuple(sorted({row[0] for row in rows}))


def _microblog_posts():
    """The lens (§4.1): posts in a microblogs community, local or a peer's."""
    return Post.community_id.in_(select(Community.id).where(Community.kind == COMMUNITY_KIND_MICROBLOGS))


def _posts(user, restrictions, listing: Listing):
    return post_listing(user, restrictions, listing, KEYSET_PAGES).posts


def _muted(user) -> list[int]:
    return muted_ids(user.id) if user else []


def _merge(sources: list[list[Entry]], limit: int) -> Timeline:
    entries = sorted((entry for source in sources for entry in source), key=lambda entry: entry.key, reverse=True)
    older = entries[limit - 1].cursor if len(entries) > limit else None
    return Timeline(_fold(entries[:limit]), older)


def _fold(entries: list[Entry]) -> list[Entry]:
    """Replies to one post on a page become one entry, the newest; a post on the page takes its replies itself."""
    kept, by_post = [], {}
    posts_here = {entry.post.id: entry for entry in entries if entry.kind == 'post'}
    for entry in entries:
        if entry.kind == 'reply':
            host = posts_here.get(entry.post.id) or by_post.get(entry.post.id)
            if host is not None:
                host.more.append(entry.reply)
                continue
            by_post[entry.post.id] = entry
        kept.append(entry)
    return kept


def unfolded(entries: list[Entry]) -> list[Entry]:
    """A page's entries with each folded reply an entry of its own again, newest first (the owner's C2S read of a
    timeline lists every one: spec 2026-12-21-c2s-timelines-read-design T4)."""
    replies = [Entry('reply', reply.posted_at or reply.created_at, reply.id, reply.post, reply=reply)
               for entry in entries for reply in entry.more]
    return sorted([*entries, *replies], key=lambda entry: entry.key, reverse=True)


def _authors(user) -> tuple[int, ...]:
    """Whose posts Following shows: the people the viewer follows, and the viewer."""
    return tuple(sorted(set(followed_ids(user.id)) | {user.id}))


def _following_posts(user, restrictions, authors, muted):
    """Following's posts: the authors' microblog posts the viewer may list."""
    # a set of authors' listing leaves out whom the viewer blocked, as its replies (comment_listing) and boosts do
    posts = _posts(user, restrictions, Listing(sort='', person_ids=authors, ignore_sticky=True)) \
        .filter(_microblog_posts(), feed_posts_clause())
    return posts.filter(Post.user_id.not_in(muted)) if muted else posts


def _followed_tag_ids(user) -> tuple[int, ...]:
    """The hashtags whose posts Following shows (spec 2026-12-12 TD1): the viewer's followed ones, when they asked for
    them in their home feed, else none."""
    return tuple(sorted(featured.followed_tag_ids(user.id))) if user.home_followed_tags else ()


def _tagged_posts(user, restrictions, authors, tag_ids, muted):
    """Following's hashtag posts (TD1): the microblog posts the viewer may list that carry a hashtag they follow, as
    the Mastodon home timeline's tag source has them. None an author source already brings (the authors' microblog
    posts that pass the feed clause), so no post comes twice and the author's entry wins."""
    posts = _posts(user, restrictions, Listing(sort='', tag_ids=tag_ids, ignore_sticky=True)) \
        .filter(_microblog_posts(), feed_posts_clause(), Post.user_id.not_in(authors))
    return posts.filter(Post.user_id.not_in(muted)) if muted else posts


def _tag_entries(posts: list[Post], tag_ids: tuple[int, ...]) -> list[Entry]:
    """Entries for hashtag posts, each naming the first followed hashtag it carries (by name)."""
    if not posts:
        return []
    followed = set(tag_ids)
    carried = {}
    rows = db.session.query(post_tag.c.post_id, Tag).join(Tag, Tag.id == post_tag.c.tag_id) \
        .filter(post_tag.c.post_id.in_([post.id for post in posts]), Tag.id.in_(followed)).order_by(Tag.name)
    for post_id, tag in rows:
        carried.setdefault(post_id, tag)
    return [Entry('post', post.posted_at, post.id, post, tag=carried.get(post.id)) for post in posts]


def _following_replies(user, restrictions, authors, muted):
    """Following's replies: the authors' replies in microblog conversations the viewer may list, under a root and a
    parent the viewer may see."""
    # A conversation entry shows its root as well, so a root must be one the viewer may list: the microblogs
    # community's own listing for them (visibility, blocks, published, not deleted), not merely in the lens
    # (security review, 2026-11-30: a reply to a followers-only or blocked author's post named that post)
    community_ids = _microblogs_ids()
    roots = _posts(user, restrictions, Listing(sort='', community_ids=community_ids, ignore_sticky=True)) \
        .with_entities(Post.id).order_by(None) if community_ids else select(Post.id).where(Post.id.is_(None))
    # and a reply to a reply answers someone: one the viewer may not see (its audience, or whom they blocked) is not
    # theirs to learn of through the answer (Microblog Live, 2026-12-01)
    parent = aliased(PostReply)
    seen_parent = exists().where(parent.id == PostReply.parent_id, visible_to_clause(parent, user.id),
                                 parent.user_id.not_in(restrictions.blocked_person_ids),
                                 parent.instance_id.not_in(restrictions.blocked_instance_ids))
    replies = comment_listing(user.id, restrictions, CommentListing(person_ids=authors)).replies \
        .filter(feed_replies_clause(), PostReply.deleted.is_(False), PostReply.post_id.in_(roots),
                or_(PostReply.parent_id.is_(None), seen_parent))
    return replies.filter(PostReply.user_id.not_in(muted)) if muted else replies


def following(user, before: tuple | None = None, limit: int = PAGE) -> Timeline:
    """The viewer's people, in time order (idea 19: chronological, and it ends): their microblog posts and the
    viewer's own, their replies in microblog conversations, and the posts they boosted, Group posts included (Q3);
    and, when the viewer asked for them, the microblog posts carrying a hashtag they follow (spec 2026-12-12 TD1)."""
    restrictions = Restrictions(user.id)
    authors = _authors(user)
    muted = _muted(user)
    take = limit + 1

    posts = _following_posts(user, restrictions, authors, muted)
    replies = _following_replies(user, restrictions, authors, muted)
    boosted = _posts(user, restrictions, Listing(sort='', boosted_by=authors, ignore_sticky=True)) \
        .filter(Post.user_id.not_in(muted)).with_entities(Post.id).order_by(None)   # a muted author, boosted or not
    boosts = db.session.query(PostBoost).filter(PostBoost.user_id.in_(authors), PostBoost.post_id.in_(boosted))
    if muted:
        boosts = boosts.filter(PostBoost.user_id.not_in(muted))
    if restrictions.blocked_person_ids:
        boosts = boosts.filter(PostBoost.user_id.not_in(restrictions.blocked_person_ids))
    if restrictions.blocked_instance_ids:   # a booster on an instance the viewer blocked, followed or not
        boosts = boosts.filter(PostBoost.user_id.not_in(
            select(User.id).where(User.instance_id.in_(restrictions.blocked_instance_ids))))

    tag_ids = _followed_tag_ids(user)
    tagged_rows = _cut(_tagged_posts(user, restrictions, authors, tag_ids, muted), Post.posted_at, Post.id, 0,
                       before, take).all() if tag_ids else []

    replied_at = func.coalesce(PostReply.posted_at, PostReply.created_at)
    post_rows = _cut(posts, Post.posted_at, Post.id, 0, before, take).all()
    reply_rows = _cut(replies, replied_at, PostReply.id, 1, before, take).all()
    boost_rows = _cut(boosts, PostBoost.created_at, PostBoost.id, 2, before, take).all()
    boosted_posts = {post.id: post for post in Post.query.filter(Post.id.in_([b.post_id for b in boost_rows]))} \
        if boost_rows else {}
    boosters = {person.id: person for person in User.query.filter(User.id.in_({b.user_id for b in boost_rows}))} \
        if boost_rows else {}
    return _merge([
        [Entry('post', post.posted_at, post.id, post) for post in post_rows],
        _tag_entries(tagged_rows, tag_ids),
        [Entry('reply', reply.posted_at or reply.created_at, reply.id, reply.post, reply=reply) for reply in reply_rows],
        [Entry('boost', boost.created_at, boost.id, boosted_posts[boost.post_id], booster=boosters[boost.user_id])
         for boost in boost_rows],
    ], limit)


def _microblogs_ids() -> tuple[int, ...]:
    """Every domain's local microblogs community's id, the primary's first, without creating one (a read never
    writes): one shared pool (spec 2026-12-09-per-domain-microblogs-design.md PM5)."""
    return local_microblogs_ids()


def _public_microblogs(user, local: bool, before: tuple | None, limit: int) -> Timeline:
    """Every domain's microblogs community's posts as its page would list them for this viewer (private communities,
    visibility, blocks and content filters through the shared listing); `local`: only this site's people's. Every
    microblog post lands in one of them (app.activitypub.util.find_microblogging_community)."""
    posts = _public_posts(user, local)
    if posts is None:
        return Timeline([], None)
    rows = _cut(posts, Post.posted_at, Post.id, 0, before, limit + 1).all()
    return _merge([[Entry('post', post.posted_at, post.id, post) for post in rows]], limit)


def _public_posts(user, local: bool):
    """This server's (`local`: the local feed domains' people's) or every server's public microblog posts the viewer may list; None without a microblogs
    community."""
    community_ids = _microblogs_ids()
    if not community_ids:
        return None
    restrictions = Restrictions(user.id if user else None)
    posts = _posts(user, restrictions, Listing(sort='', community_ids=community_ids, ignore_sticky=True))
    if local:
        posts = posts.filter(Post.instance_id.in_(local_feed_instance_ids()))
    if muted := _muted(user):
        posts = posts.filter(Post.user_id.not_in(muted))
    return posts


def live(user, tab: str, post_ids) -> list[Entry]:
    """Which of `post_ids` (what the microblogs community's Live fragment found: app.community.live) the signed-in
    `user`'s `tab` ('local' or 'federated') lists, newest first, as entries. Through the tab's own query, so whatever
    the page leaves out (blocks, mutes, visibility, hidden here, unpublished, the lens) never arrives live."""
    posts = _public_posts(user, tab == 'local')
    if posts is None or not post_ids:
        return []
    rows = posts.filter(Post.id.in_(sorted(post_ids))).order_by(None).order_by(desc(Post.posted_at), desc(Post.id))
    return [Entry('post', post.posted_at, post.id, post) for post in rows if readable(post, user.id)]


def _post_sources(user, restrictions, authors, muted) -> list:
    """Following's post queries with the hashtags each one is for: the authors' (none), and the followed hashtags'
    when the viewer has them in their feed (TD1)."""
    sources = [(_following_posts(user, restrictions, authors, muted), ())]
    if tag_ids := _followed_tag_ids(user):
        sources.append((_tagged_posts(user, restrictions, authors, tag_ids, muted), tag_ids))
    return sources


def following_cursor(user) -> tuple[int, int]:
    """Where Following's Live starts: the newest post and reply its page lists for `user` (0 for none). Rows the
    viewer may see only, so the cursor tells nothing of any other."""
    restrictions, authors, muted = Restrictions(user.id), _authors(user), _muted(user)
    post_id = max((source.order_by(None).with_entities(func.max(Post.id)).scalar() or 0
                   for source, _ in _post_sources(user, restrictions, authors, muted)), default=0)
    reply_id = _following_replies(user, restrictions, authors, muted).order_by(None) \
        .with_entities(func.max(PostReply.id)).scalar()
    return post_id or 0, reply_id or 0


def live_following(user, after: tuple[int, int], since: datetime, limit: int) -> tuple[list[Entry], tuple[int, int]]:
    """What Following's Live brings `user`: the posts and replies its page lists that are newer than the cursor
    `after` (the newest post id and reply id they were shown) and than `since`, at most `limit` of each, as entries,
    newest first; and the cursor past them. Only rows the viewer may see move it."""
    after_post, after_reply = after
    restrictions, authors, muted = Restrictions(user.id), _authors(user), _muted(user)
    tagged = {}
    posts = []
    for source, tag_ids in _post_sources(user, restrictions, authors, muted):
        rows = source.filter(Post.id > after_post, Post.posted_at > since) \
            .order_by(None).order_by(desc(Post.posted_at), desc(Post.id)).limit(limit).all()
        if tag_ids:
            tagged.update((entry.post.id, entry) for entry in _tag_entries(rows, tag_ids))
        posts.extend(rows)
    posts = sorted(posts, key=lambda post: (post.posted_at, post.id), reverse=True)[:limit]
    replied_at = func.coalesce(PostReply.posted_at, PostReply.created_at)
    replies = _following_replies(user, restrictions, authors, muted) \
        .filter(PostReply.id > after_reply, replied_at > since) \
        .order_by(None).order_by(desc(replied_at), desc(PostReply.id)).limit(limit).all()
    posts = [post for post in posts if readable(post, user.id)]
    replies = [reply for reply in replies if readable(reply, user.id)]
    cursor = (max((post.id for post in posts), default=after_post),
              max((reply.id for reply in replies), default=after_reply))
    entries = _merge([[tagged.get(post.id) or Entry('post', post.posted_at, post.id, post) for post in posts],
                      [Entry('reply', reply.posted_at or reply.created_at, reply.id, reply.post, reply=reply)
                       for reply in replies]], len(posts) + len(replies)).entries
    return entries, cursor


def local(user, before: tuple | None = None, limit: int = PAGE) -> Timeline:
    """Public microblog posts by this site's people."""
    return _public_microblogs(user, True, before, limit)


def federated(user, before: tuple | None = None, limit: int = PAGE) -> Timeline:
    """Public microblog posts from everywhere this site has heard of."""
    return _public_microblogs(user, False, before, limit)


def quiet_friends(user, shown: int = QUIET_SHOWN) -> list[tuple[User, Post]]:
    """People the viewer follows who post now and then (idea 11), newest first, each with their latest post the viewer
    may see. Nothing is ranked but recency."""
    people = followed_ids(user.id)
    if not people:
        return []
    now = utcnow()
    restrictions = Restrictions(user.id)
    posts = _posts(user, restrictions, Listing(sort='', person_ids=people, ignore_sticky=True)) \
        .filter(_microblog_posts(), feed_posts_clause(), Post.posted_at > now - QUIET_SINCE)
    recent = func.count(case((Post.posted_at > now - QUIET_WINDOW, 1)))
    rows = posts.order_by(None).with_entities(Post.user_id, recent, func.max(Post.posted_at)) \
        .group_by(Post.user_id).all()
    quiet = sorted(((latest, person_id) for person_id, count, latest in rows if count <= QUIET_POSTS), reverse=True)
    quiet = quiet[:shown]
    if not quiet:
        return []
    latest = posts.filter(or_(*(and_(Post.user_id == person_id, Post.posted_at == at) for at, person_id in quiet))) \
        .order_by(None).all()
    by_person = {post.user_id: post for post in latest}
    people_rows = {person.id: person for person in User.query.filter(User.id.in_([pid for _, pid in quiet]))}
    return [(people_rows[pid], by_person[pid]) for _, pid in quiet if pid in by_person]


THREAD_ROWS = 200   # a self-thread longer than this many of the author's replies is counted to here


def thread_lengths(posts: list[Post], viewer_id=None) -> dict[int, int]:
    """For each post with a self-thread, how many notes the viewer may see in it: the post and its author's own replies,
    each to the one before (idea 6, "Thread · 1 of N"). Posts without one are left out.

    In SQL, the author's own replies that the viewer may see (a followers-only or this-server-only one counts only for
    whom it shows to), at most THREAD_ROWS per page of posts: a popular post's thousands of replies are never read
    (security review)."""
    if not posts:
        return {}
    authored = or_(*(and_(PostReply.post_id == post.id, PostReply.user_id == post.user_id) for post in posts))
    rows = db.session.query(PostReply.id, PostReply.post_id, PostReply.parent_id) \
        .filter(authored, PostReply.deleted.is_(False), visible_to_clause(PostReply, viewer_id))
    if not viewer_id:   # this server's own posts are its members'
        rows = rows.filter(PostReply.local_only.isnot(True))
    rows = rows.order_by(PostReply.depth, PostReply.id).limit(THREAD_ROWS)
    chain_end, lengths = {}, {}
    for reply_id, post_id, parent_id in rows:
        if parent_id is None and post_id not in chain_end:
            chain_end[post_id], lengths[post_id] = reply_id, 2
        elif parent_id is not None and chain_end.get(post_id) == parent_id:
            chain_end[post_id] = reply_id
            lengths[post_id] += 1
    return lengths


def reply_ancestors(reply: PostReply, viewer_id) -> list[PostReply]:
    """The replies above `reply`, top-down, that the viewer may see: from its `path` when that is whole, else by
    walking `parent_id`. A deleted ancestor stays (its place in the conversation does); the template says so."""
    ids = [row_id for row_id in (reply.path or [])[1:-1]]
    found = {row.id: row for row in PostReply.query.filter(PostReply.id.in_(ids))} if ids else {}
    if ids and len(found) == len(ids) and (reply.parent_id is None or ids[-1] == reply.parent_id):
        chain = [found[row_id] for row_id in ids]
    else:
        chain, parent_id, seen = [], reply.parent_id, set()
        while parent_id is not None and parent_id not in seen:
            seen.add(parent_id)
            parent = db.session.get(PostReply, parent_id)
            if parent is None:
                break
            chain.append(parent)
            parent_id = parent.parent_id
        chain.reverse()
    # what the viewer blocked, or what is hidden here, is left out as their own pages leave it (security review)
    restrictions = Restrictions(viewer_id)
    blocked_people, blocked_instances = set(restrictions.blocked_person_ids), set(restrictions.blocked_instance_ids)
    return [row for row in chain if can_view(row, viewer_id) and not hidden_here(row, signed_in=bool(viewer_id))
            and row.user_id not in blocked_people and row.instance_id not in blocked_instances]
