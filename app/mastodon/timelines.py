"""Mastodon's timelines, a status and its thread. The lists come from the shared read layer (app.reads), so the viewer's
blocks, memberships and visibility apply as in the alpha API; a profile's pinned posts from app.profiles.

- public: the posts of the communities shown in All; `local` the local feed's communities, `remote` the posts from other
  servers.
- home: the posts and comments of the people the viewer follows, and their own, as far as each local author's
  microblog feed setting carries them (app.microblog_feed); and the posts of the hashtags they follow.
- list/:id: a community the viewer joined is a list; its timeline is the community's posts.
- tag/:name: posts carrying the hashtag.
- link?url=: posts linking that URL.
- accounts/:id/statuses: a person's posts and, unless `exclude_replies`, comments; for a local person, only what their
  microblog feed setting carries.
"""
from flask import g, jsonify, request
from sqlalchemy import and_, not_, select
from sqlalchemy.orm.exc import NoResultFound

from app.extensions import db
from app.constants import POST_TYPE_GALLERY, POST_TYPE_IMAGE
from app.feed_levels import FRONT_PAGE
from app.local_only import hidden_here
from app.mastodon import bp
from app.mastodon.chats import chat_context, chat_status, find_chat, readable_chat
from app.mastodon.ids import find_status
from app.microblog_feed import feed_posts_clause, feed_replies_clause
from app.mastodon.readable import readable
from app.mastodon.paging import Source, link_header, page, window
from app.mastodon.statuses import Page
from app.models import Community, CommunityFlair, CommunityMember, Post, PostReply, Tag, UserFollower
from app.oauth_server.protect import require_oauth
from app.reads import post as reads_post
from app.reads import users as reads_users
from app.reads.posts import C2S_KEYSET_PAGES, KEYSET_PAGES, Listing, Spelling, post_listing
from app.reads.replies import WHOLE_THREAD, CommentListing, comment_listing, reply_tree, thread_replies
from app.reads.viewer import Restrictions
from app.shared import featured
from app.shared import user as shared_user
from app.storefront import hosted_instance_ids, on_local_feed_domains, unboosted_order_by
from app.visibility import can_view
from app.profiles import pinned_posts_for

_PG_INT_MAX = 2 ** 31 - 1
_MEDIA = (POST_TYPE_IMAGE, POST_TYPE_GALLERY)


def _not_found():
    """Mastodon's 404 answer."""
    return jsonify({'error': 'Record not found'}), 404


def _truthy(name: str) -> bool:
    """Whether a field of the query means yes."""
    return request.args.get(name, '').lower() in ('1', 'true')


def _viewer_id() -> int | None:
    """The signed-in person's id, or None."""
    return g.oauth_user.id if g.oauth_user else None


def _restrictions() -> Restrictions:
    """The viewer's blocks and memberships."""
    return Restrictions(_viewer_id())


def _posts(listing: Listing, spelling: Spelling = KEYSET_PAGES):
    """The posts of a listing, as the viewer is shown them, spelt as `spelling` (the C2S reads pass C2S_KEYSET_PAGES,
    which keeps event posts). Its order is left to the caller."""
    return post_listing(g.oauth_user, _restrictions(), listing, spelling).posts


def _of_flair(posts, flair_id: int | None):
    """`posts` narrowed to those carrying the flair `flair_id`, or all of them for None: the C2S read of a community's
    posts of one flair."""
    return posts if flair_id is None else posts.filter(Post.flair.any(CommunityFlair.id == flair_id))


def _comments(listing: CommentListing):
    """The comments of a listing, as the viewer is shown them."""
    return comment_listing(_viewer_id(), _restrictions(), listing).replies


def _without_muted(sources: list[Source]) -> list[Source]:
    """A timeline leaves out whom the viewer muted (their profile and threads still show them, as Mastodon's do)."""
    muted = shared_user.muted_ids(g.oauth_user.id) if g.oauth_user else []
    if not muted:
        return sources
    return [Source(source.query.filter(source.model.user_id.not_in(muted)), source.model) for source in sources]


def _respond(sources: list[Source]):
    """A page of the statuses the sources hold, with its Link header."""
    viewer_id = _viewer_id()
    rows = page(sources, window(request.args, lambda row: readable(row, viewer_id)))
    response = jsonify(Page(g.oauth_user, rows).statuses(rows))
    if (link := link_header(rows)) is not None:
        response.headers['Link'] = link
    return response


def _media_only() -> bool:
    """`only_media`, or Pixelfed's `_pe=1` on an account's statuses: Pixelfed's app shows a profile's photos and videos
    alone, dropping the rest of each page it gets, so a page of text posts showed an empty grid."""
    return _truthy('only_media') or request.args.get('_pe') == '1'


def _only_media(query, wanted: bool):
    """The posts with pictures alone, when `wanted`."""
    return query.filter(Post.type.in_(_MEDIA)) if wanted else query


def _local_communities(posts):
    """`posts` in the local feed domains' own communities (this domain's, or every domain's when it says so): the
    public timeline's `local` (Listing type Local)."""
    return posts.filter(Community.ap_id.is_(None), on_local_feed_domains(Community))


def _placed(posts, local: bool, remote: bool):
    """`local` this domain's communities, `remote` posts from other servers, as the public timeline narrows them."""
    if local:
        posts = _local_communities(posts)
    if remote:
        posts = posts.filter(Post.instance_id.not_in(hosted_instance_ids()))
    return posts


def public_sources(local: bool, remote: bool, only_media: bool) -> list[Source]:
    """The public timeline's posts. Every `*_sources` here gives a timeline as one query per table, and reads
    g.oauth_user: the route pages them, and the streaming server (app.mastodon.streaming.render) narrows them to the one
    row it was told of, so a stream sends exactly what the timeline lists."""
    posts = _posts(Listing(type='Local' if local else 'All', sort='', ignore_sticky=True))
    posts = _placed(posts, False, remote)
    return _without_muted([Source(_only_media(posts, only_media), Post)])


def tag_sources(tag: str, local: bool, remote: bool, only_media: bool) -> list[Source]:
    """The posts carrying a hashtag."""
    posts = _placed(_posts(Listing(sort='', ignore_sticky=True, tag=tag.lower().lstrip('#'))), local, remote)
    return _without_muted([Source(_only_media(posts, only_media), Post)])


@bp.route('/api/v1/timelines/public')
@require_oauth('read:statuses', optional=True)
def public_timeline():
    """The public timeline."""
    return _respond(public_sources(_truthy('local'), _truthy('remote'), _truthy('only_media')))


@bp.route('/api/v1/timelines/tag/<tag>')
@require_oauth('read:statuses', optional=True)
def tag_timeline(tag):
    """A hashtag's timeline."""
    return _respond(tag_sources(tag, _truthy('local'), _truthy('remote'), _truthy('only_media')))


@bp.route('/api/v1/timelines/link')
@require_oauth('read:statuses', optional=True)
def link_timeline():
    """The posts linking the URL `url` that All shows. Mastodon answers this for a trending link only; here any link
    will do."""
    url = request.args.get('url', '').strip()
    if not url:
        return jsonify({'error': 'Validation failed: url is missing'}), 422
    posts = _posts(Listing(type='All', sort='', ignore_sticky=True)).filter(Post.url == url)
    return _respond(_without_muted([Source(posts, Post)]))


def _followed_ids(user_id: int) -> tuple[int, ...]:
    """The person and everyone they follow."""
    rows = db.session.query(UserFollower.remote_user_id).filter(UserFollower.local_user_id == user_id,
                                                                UserFollower.is_inward.is_(False),
                                                                UserFollower.is_accepted.is_(True))
    return tuple({row[0] for row in rows} | {user_id})


def home_sources() -> list[Source]:
    """The home timeline: posts and comments of the people followed, and the posts of the hashtags followed."""
    people = _followed_ids(g.oauth_user.id)
    posts = _posts(Listing(sort='', person_ids=people, ignore_sticky=True)).filter(feed_posts_clause())
    comments = _comments(CommentListing(person_ids=people)).filter(feed_replies_clause())
    sources = [Source(posts, Post), Source(comments, PostReply)]
    if tag_ids := tuple(featured.followed_tag_ids(g.oauth_user.id)):
        # none the first source already pages (a followed person's post their feed carries), so no post comes twice
        tagged = _posts(Listing(sort='', tag_ids=tag_ids, ignore_sticky=True)).filter(
            not_(and_(Post.user_id.in_(people), feed_posts_clause())))
        sources.append(Source(tagged, Post))
    return _without_muted(sources)


def inbox_sources() -> list[Source]:
    """The owner's C2S inbox: the home timeline and the posts of the communities they joined, each under the same
    blocks, mutes and visibility rules, without their own posts and comments, which are their outbox. Two sources may
    hold the same post (a followed person's post in a joined community); the reader drops the repeat."""
    me = g.oauth_user.id
    joined = _without_muted([Source(_posts(Listing(type='Subscribed', sort='', ignore_sticky=True)), Post)])
    return [Source(source.query.filter(source.model.user_id != me), source.model)
            for source in home_sources() + joined]


def _front_page_ids():
    """The communities the owner joined and keeps on their front page."""
    return select(CommunityMember.community_id).where(CommunityMember.user_id == g.oauth_user.id,
                                                      CommunityMember.feed_level == FRONT_PAGE)


def front_page_sources() -> list[Source]:
    """The posts of the communities the owner joined and keeps on their front page, as the website's Joined tab draws
    them."""
    posts = _posts(Listing(type='Subscribed', sort='', ignore_sticky=True), C2S_KEYSET_PAGES).filter(
        Post.community_id.in_(_front_page_ids()))
    return _without_muted([Source(posts, Post)])


def sorted_posts(sort: str, community_id: int | None = None, flair_id: int | None = None):
    """The posts a community's read (`community_id`) or the front page's lists, ordered by the listing's `sort` (one of
    post_listing's: Hot, Active, New, Old or a named Top), pinned posts first as the website shows them: the C2S sorted
    read, with event posts, and a community's narrowed to the flair `flair_id` when given. Hot orders by its ranking,
    then time, as a community's page does, without the storefront's domain boost."""
    listing = Listing(sort=sort, community_id=community_id) if community_id is not None else \
        Listing(type='Subscribed', sort=sort)
    built = post_listing(g.oauth_user, _restrictions(), listing, C2S_KEYSET_PAGES)
    posts = _of_flair(built.posts, flair_id)
    if community_id is None:
        posts = posts.filter(Post.community_id.in_(_front_page_ids()))
    if built.boosted:
        posts = posts.order_by(*unboosted_order_by(*built.boosted))
    return _without_muted([Source(posts, Post)])[0].query


@bp.route('/api/v1/timelines/home')
@require_oauth('read:statuses')
def home_timeline():
    """The home timeline."""
    return _respond(home_sources())


def joined(user_id: int, community_id: int) -> Community | None:
    """The community `community_id` when the person is a member (not banned) and it is not hidden here: their list."""
    if community_id > _PG_INT_MAX:
        return None
    community = db.session.query(Community).join(CommunityMember, CommunityMember.community_id == Community.id).filter(
        CommunityMember.user_id == user_id, CommunityMember.is_banned == False, Community.id == community_id).first()
    return community if community is not None and not hidden_here(community, True) else None


def community_sources(community_id: int, c2s: bool = False, flair_id: int | None = None) -> list[Source]:
    """A community's posts as the viewer is shown them, joined or not (the caller decides whether they may see it): the
    list timeline's source, and with `c2s` the C2S read of a community's posts, which lists event posts and may be
    narrowed to the flair `flair_id`."""
    listing = Listing(sort='', community_id=community_id, ignore_sticky=True)
    posts = _of_flair(_posts(listing, C2S_KEYSET_PAGES if c2s else KEYSET_PAGES), flair_id)
    return _without_muted([Source(posts, Post)])


def feed_sources(feed_id: int) -> list[Source]:
    """A feed's posts as the viewer is shown them (the caller checked they may read it): the C2S read of a feed's
    posts."""
    return _without_muted([Source(_posts(Listing(sort='', feed_id=feed_id, ignore_sticky=True), C2S_KEYSET_PAGES), Post)])


def topic_sources(topic_id: int) -> list[Source]:
    """A topic's posts as the viewer is shown them, its sub-topics' too when it says so."""
    return _without_muted([Source(_posts(Listing(sort='', topic_id=topic_id, ignore_sticky=True), C2S_KEYSET_PAGES),
                                  Post)])


def list_sources(list_id: int) -> list[Source] | None:
    """The list's statuses, or None when it is not one of the viewer's lists."""
    if joined(g.oauth_user.id, list_id) is None:
        return None
    return community_sources(list_id)


@bp.route('/api/v1/timelines/list/<int:list_id>')
@require_oauth('read:lists')
def list_timeline(list_id):
    """A list's timeline."""
    sources = list_sources(list_id)
    return _not_found() if sources is None else _respond(sources)


@bp.route('/api/v1/accounts/<int:account_id>/statuses')
@require_oauth('read:statuses', optional=True)
def account_statuses(account_id):
    """An account's statuses, or with `pinned` those pinned to its profile, in the person's order."""
    if account_id > _PG_INT_MAX:
        return _not_found()
    try:
        person = reads_users.person_by_id(account_id, g.oauth_user is not None, reads_users.BY_NAME)
    except NoResultFound:
        return _not_found()
    if _truthy('pinned'):
        rows = pinned_posts_for(person, g.oauth_user)
        return jsonify(Page(g.oauth_user, rows).statuses(rows))
    posts = _posts(Listing(sort='', person_id=person.id, ignore_sticky=True)).filter(feed_posts_clause())
    media_only = _media_only()
    sources = [Source(_only_media(posts, media_only), Post)]
    if not _truthy('exclude_replies') and not media_only:
        sources.append(Source(_comments(CommentListing(person_id=person.id)).filter(feed_replies_clause()), PostReply))
    return _respond(sources)


def _status_row(raw: str):
    """The post or comment an id names, if the viewer may read it, or None."""
    row = find_status(raw)
    return row if readable(row, _viewer_id()) else None


@bp.route('/api/v1/statuses/<status_id>')
@require_oauth('read:statuses', optional=True)
def get_status(status_id):
    """One status, or a chat message as one."""
    if (message := find_chat(status_id)) is not None:
        if not readable_chat(message, _viewer_id()):
            return _not_found()
        return jsonify(chat_status(message, _viewer_id()))
    row = _status_row(status_id)
    if row is None:
        return _not_found()
    return jsonify(Page(g.oauth_user, [row]).statuses([row])[0])


def _flatten(entries: list[dict]) -> list:
    """The comments of a reply tree, in thread order."""
    rows = []
    for entry in entries:
        rows.append(entry['comment'])
        rows += _flatten(entry['replies'])
    return rows


def _ancestors(reply: PostReply, viewer_id) -> list:
    """The post, then the readable comments above this one, outermost first."""
    chain = []
    parent_id = reply.parent_id
    while parent_id is not None:
        parent = db.session.get(PostReply, parent_id)
        if parent is None:
            break
        chain.append(parent)
        parent_id = parent.parent_id
    return [reply.post] + [row for row in reversed(chain) if readable(row, viewer_id)]


@bp.route('/api/v1/statuses/<status_id>/context')
@require_oauth('read:statuses', optional=True)
def status_context(status_id):
    """Ancestors from the post down, descendants in thread order: the comments the viewer may read whose every parent
    they may read too (a reply to one they cannot see would hang from nothing)."""
    if (message := find_chat(status_id)) is not None:
        if not readable_chat(message, _viewer_id()):
            return _not_found()
        return jsonify(chat_context(message, _viewer_id()))
    row = _status_row(status_id)
    if row is None:
        return _not_found()
    viewer_id = _viewer_id()
    post = row if isinstance(row, Post) else row.post
    thread = [reply for reply in thread_replies(post, g.oauth_user, _restrictions(), 'old', WHOLE_THREAD)
              if not reply.deleted and can_view(reply, viewer_id)]
    tree = reply_tree(thread)
    if isinstance(row, PostReply):
        found = next((entry for entry in _depth_first(tree) if entry['comment'].id == row.id), None)
        descendants = _flatten(found['replies']) if found is not None else []
        ancestors = _ancestors(row, viewer_id)
    else:
        descendants, ancestors = _flatten(tree), []
    statuses = Page(g.oauth_user, ancestors + descendants).statuses(ancestors + descendants)
    return jsonify({'ancestors': statuses[:len(ancestors)], 'descendants': statuses[len(ancestors):]})


def _depth_first(entries: list[dict]):
    """Every entry of the tree, depth first."""
    for entry in entries:
        yield entry
        yield from _depth_first(entry['replies'])
