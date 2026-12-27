"""The reading half of the ActivityPub client-to-server API (spec docs/superpowers/specs/2026-12-18-c2s-api-design.md §3
and the later C2S read specs): what a signed-in member may read of their own (outbox, inbox, likes, saves, follows,
notifications, messages, blocks) and of this server (communities, people, timelines, Tube, search, tags, comments).

Mostly in pairs: `*_reader_refused` checks the request's token, and `*_page` gives one page of rows, which
app.activitypub.routes renders. The writing half, the outbox, is app.activitypub.c2s; feeds and topics are listed by
c2s_feeds, and the blocks of anything but people, mutes and filters by c2s_mutes."""
import re
from datetime import datetime, timedelta

from flask import g, jsonify, request
from sqlalchemy import desc, func

from app.activitypub import actor_lookup as activitypub_actor, c2s_media, reader_media
from app.activitypub.entitlement import bearer_read_refused
from app.activitypub.person import conversation_url, image_object, person_comments_url, person_posts_url
from app.activitypub.signature import default_context
from app.activitypub.util import create_activity_of
from app.bearer import bearer_credentials
from app.chat import membership
from app.chat.util import message_attachments
from app.constants import NOTIF_FOLLOW, NOTIF_FOLLOW_REQUEST
from app.extensions import db
from app.federation_urls import owner_domain
from app.local_only import hidden_here, without_hidden_here, without_local_only_actors
from app.mastodon import timelines
from app.mastodon.chats import conversation_messages, conversations_after, member_conversation, listed_conversations, \
    unread_messages
from app.mastodon.ids import bound, kind_of, posted
from app.mastodon.kinds import KINDS as NOTIFICATION_KIND_NAMES
from app.mastodon.notifications import shown
from app.mastodon.paging import Source, Window, page
from app.mastodon.readable import readable
from app.media_paths import media_of
from app.models import ChatMessage, Community, CommunityMember, Conversation, Notification, Post, PostBookmark, \
    PostReply, PostReplyBookmark, PostReplyVote, PostVote, User, UserBlock, UserFollower
from app.oauth_scopes import covers
from app.oauth_server.protect import bearer_token, insufficient_scope, record_use
from app.reads import timeline, tube
from app.reads.posts import KEYSET_PAGES, OFFSET_PAGES, Listing, post_listing
from app.reads.replies import WHOLE_THREAD, CommentListing, comment_listing, reply_tree, thread_replies
from app.reads.users import directory_people
from app.reads.viewer import Restrictions
from app.storefront import domain_base_url
from app.utils import blocked_communities, blocked_or_banned_instances, communities_banned_from, ap_datetime
from app.visibility import can_view


def known_actor(url: str):
    """The person or community `url` names, if known here; never fetched (C3). None for another server's banned or
    deleted one; but a deleted person or a banned community of this server's own is returned, so the caller checks."""
    if not activitypub_actor.validate_remote_actor(url):
        return None
    found = activitypub_actor.find_actor_by_url(url)
    return found if isinstance(found, (User, Community)) else None


def _blocked_people(user: User):
    return User.query.join(UserBlock, UserBlock.blocked_id == User.id).filter(UserBlock.blocker_id == user.id,
                                                                              User.deleted.is_(False))


def _banned_from(owner: User) -> list[int]:
    """The communities the owner is banned from, read once a request (a page of 50 items asks for each)."""
    memo = g.setdefault('c2s_banned_from', {})
    if owner.id not in memo:
        memo[owner.id] = communities_banned_from(owner.id)
    return memo[owner.id]


def reads_own_outbox(user: User):
    """Whether this GET of `user`'s outbox is its owner's, with a Bearer token covering `read:statuses` (spec §3): True
    for the owner's, False for anyone else's or none (another scheme is a peer's business), or the refusal of an invalid
    token (401) or of the owner's without the scope (403)."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return False
    token = bearer_token()
    if token is None:
        return invalid_token()
    if token.user_id != user.id:
        return False
    if not covers(token.scope, 'read:statuses'):
        return insufficient_scope('read:statuses')
    record_use(token)
    return True


def invalid_token():
    response = jsonify({'error': 'The access token is invalid'})
    response.headers['WWW-Authenticate'] = 'Bearer error="invalid_token"'
    return response, 401


def inbox_reader_refused(user: User):
    """None when this GET of `user`'s inbox is its owner's, with a Bearer token covering `read:statuses` (spec
    2026-12-19-c2s-inbox-read-design I5), else the refusal, as owner_reader_refused's."""
    return _viewer_refused(user, 'read:statuses', 'inbox')


def inbox_page(user: User, size: int) -> tuple[list, str | None, bool]:
    """One page of the owner's inbox (I2, I3): its rows newest first, at most `size`, each once; the `max_id` it
    continues from (None for the first page); and whether older rows remain. Each source gives its own top `size + 1`
    past the cursor, which together hold the top of their union, since no source repeats a row."""
    cursor = bound(request.args.get('max_id', ''), lambda row: readable(row, user.id))
    window = Window(max_id=cursor, since_id=None, min_id=None, limit=size + 1)
    rows = sorted((row for source in timelines.inbox_sources() for row in page([source], window)),
                  key=lambda row: (posted(row), kind_of(row), row.id), reverse=True)
    seen, unique = set(), []
    for row in rows:
        if (kind_of(row), row.id) not in seen:
            seen.add((kind_of(row), row.id))
            unique.append(row)
    return unique[:size], request.args['max_id'] if cursor is not None else None, len(unique) > size


def liked_reader_refused(user: User):
    """For a GET of `user`'s liked collection with a Bearer token (spec 2026-12-19-c2s-liked-read-design L5): None when
    it is the owner's and covers `read:favourites`, else the refusal. Without a Bearer the route serves the public count
    and never calls this."""
    return owner_reader_refused(user, 'read:favourites', 'likes')


def owner_reader_refused(user: User, scope: str, what: str):
    """None when the request's Bearer token is `user`'s and covers `scope`, else the refusal: 401 for no valid token,
    secure mode's own refusal or a 403 naming `what` for another person's, 403 for the owner's without the scope."""
    if (token := bearer_token()) is None:
        return invalid_token()
    if token.user_id != user.id:
        return bearer_read_refused() or (jsonify({'error': f"This token cannot read another person's {what}"}), 403)
    if not covers(token.scope, scope):
        return insufficient_scope(scope)
    record_use(token)
    return None


def _viewer_refused(user: User, scope: str, what: str):
    """As owner_reader_refused, and the owner it does not refuse is this request's viewer: the shared post, comment and
    message sources read `g.oauth_user`, as on the Mastodon API's routes."""
    refused = owner_reader_refused(user, scope, what)
    if refused is None:
        g.oauth_user = user
    return refused


_LIKED_CURSOR = re.compile(r'^(\d{1,20})-([pc])(\d{1,12})$')
_EPOCH = datetime(1970, 1, 1)
_LIKED_KINDS = ((PostVote, PostVote.post_id, Post, 'p'), (PostReplyVote, PostReplyVote.post_reply_id, PostReply, 'c'))


def liked_cursor(when: datetime, kind: str, vote_id: int) -> str:
    """The `max_id` after a liked item (L2): the vote's time in microseconds, its kind and its row."""
    return f"{(when - _EPOCH) // timedelta(microseconds=1)}-{kind}{vote_id}"


def liked_page(user: User, size: int) -> tuple[list[tuple[datetime, str, int, str]], str | None, bool]:
    """One page of the owner's likes (L2, L3): (time, kind, vote id, object id) newest first, at most `size`; the
    cursor it continues from (None for the first page); and whether older likes remain. Deleted objects, and comments
    on deleted posts, are left out. Order is (time, kind, row), a post before a comment at the same time; a vote with
    no recorded time counts as the earliest."""
    rows, cursor, more = _dated_page(_LIKED_KINDS, user, size, lambda row: row.effect > 0)
    return [(when, kind, row_id, target.ap_id) for when, kind, row_id, target in rows], cursor, more


_SAVED_KINDS = ((PostBookmark, PostBookmark.post_id, Post, 'p'), (PostReplyBookmark, PostReplyBookmark.post_reply_id,
                                                                    PostReply, 'c'))


def saved_page(user: User, size: int) -> tuple[list, str | None, str | None]:
    """One page of the owner's saves (S2), as `liked_page` pages likes: the posts and comments saved, newest first; the
    cursor it continues from; and the next page's cursor, if older saves remain. A save the owner may no longer open is
    left out, but the next cursor is the last save's on the page, shown or not, so paging still moves on."""
    rows, cursor, more = _dated_page(_SAVED_KINDS, user, size, None)
    following = liked_cursor(*rows[-1][:3]) if more else None
    return [saved for *_, saved in rows if readable(saved, user.id)], cursor, following


def _dated_page(kinds, user: User, size: int, condition) -> tuple[list, str | None, bool]:
    """A keyset page of the owner's rows of `kinds` (each (row model, its object's column, the object's model, a
    letter)), newest first, with the cursor of L2: (time, kind, row id, object), the cursor continued from, and whether
    older rows remain. Deleted objects, and comments on deleted posts, are left out; `condition` narrows the rows."""
    found = _LIKED_CURSOR.fullmatch(request.args.get('max_id', ''))
    after = None
    if found is not None:
        after = (_EPOCH + timedelta(microseconds=int(found.group(1))), found.group(2), int(found.group(3)))
    rows = []
    for row_model, object_id, model, kind in kinds:
        when = func.coalesce(row_model.created_at, _EPOCH)
        query = (db.session.query(when, row_model.id, model).join(model, model.id == object_id)
                 .filter(row_model.user_id == user.id, model.deleted.isnot(True)))
        if condition is not None:
            query = query.filter(condition(row_model))
        if model is PostReply:   # nor a comment on a deleted post (L3)
            query = query.join(Post, Post.id == PostReply.post_id).filter(Post.deleted.isnot(True))
        if after is not None:
            at, after_kind, after_id = after
            if kind == after_kind:
                query = query.filter((when < at) | ((when == at) & (row_model.id < after_id)))
            else:   # 'p' sorts above 'c' at one time
                query = query.filter(when < at if kind == 'p' else when <= at)
        rows += [(row[0], kind, row[1], row[2]) for row in query.order_by(when.desc(), row_model.id.desc()).limit(size + 1)]
    rows.sort(key=lambda row: (row[0], row[1] == 'p', row[2]), reverse=True)
    return rows[:size], request.args['max_id'] if after is not None else None, len(rows) > size


def saves_reader_refused(user: User):
    """For a GET of `user`'s saves (S2): as liked_reader_refused, with `read:bookmarks`."""
    return owner_reader_refused(user, 'read:bookmarks', 'saves')


def following_reader_refused(user: User):
    """For a GET of `user`'s following collection with a Bearer token (spec 2026-12-19-c2s-following-read-design F5):
    as liked_reader_refused, with `read:follows`."""
    return owner_reader_refused(user, 'read:follows', 'follows')


_FOLLOWING_CURSOR = re.compile(r'^([uc])(\d{1,12})$')


def following_page(user: User, size: int) -> tuple[list[tuple[str, int, str]], str | None, bool]:
    """One page of whom the owner follows (F2-F4): (kind, key, actor id), at most `size`, the people first by their
    follow row, newest first, then the communities by community; the cursor it continues from (None for the first
    page); and whether more remain. Accepted follows and memberships only, local-only ones included."""
    found = _FOLLOWING_CURSOR.fullmatch(request.args.get('max_id', ''))
    after_kind, after_key = (found.group(1), int(found.group(2))) if found is not None else (None, None)
    rows = []
    if after_kind != 'c':
        people = (db.session.query(UserFollower.id, User).join(User, User.id == UserFollower.remote_user_id)
                  .filter(UserFollower.local_user_id == user.id, UserFollower.is_inward.is_(False),
                          UserFollower.is_accepted.is_(True), User.banned.isnot(True), User.deleted.isnot(True)))
        if after_kind == 'u':
            people = people.filter(UserFollower.id < after_key)
        rows += [('u', key, person.public_url()) for key, person in
                 people.order_by(UserFollower.id.desc()).limit(size + 1)]
    if len(rows) <= size:
        communities = (db.session.query(Community).join(CommunityMember, CommunityMember.community_id == Community.id)
                       .filter(CommunityMember.user_id == user.id, CommunityMember.is_banned.isnot(True),
                               Community.banned.isnot(True), Community.ap_deleted_at.is_(None)))
        if after_kind == 'c':
            communities = communities.filter(Community.id < after_key)
        rows += [('c', community.id, community.public_url()) for community in
                 communities.order_by(Community.id.desc()).limit(size + 1 - len(rows))]
    return rows[:size], request.args['max_id'] if found is not None else None, len(rows) > size


def following_cursor(kind: str, key: int) -> str:
    """The `max_id` after a following item (F2)."""
    return f"{kind}{key}"


_SEARCH_LIMIT = 100


def communities_reader_refused(user: User, scope: str):
    """None when this GET of one of `user`'s community reads is its owner's, with a Bearer token covering `scope`
    (spec 2026-12-20-c2s-communities-read-design K6: `read:follows` for the joined list and the directory,
    `read:statuses` for a community's posts), else the refusal, as the other owner reads'."""
    return _viewer_refused(user, scope, 'communities')


def _int_arg(name: str) -> int | None:
    value = request.args.get(name, '')
    return int(value) if value.isdigit() and 0 < int(value) <= _PG_INT_MAX else None


def joined_communities_page(user: User, size: int) -> tuple[list[Community], int | None, bool]:
    """One page of the communities the owner joined (K3): what F3 holds of communities, by title (case ignored) then
    id, at most `size`; the community id it continues after (None for the first page); and whether more remain."""
    title = func.lower(Community.title)
    query = (db.session.query(Community).join(CommunityMember, CommunityMember.community_id == Community.id)
             .filter(CommunityMember.user_id == user.id, CommunityMember.is_banned.isnot(True),
                     Community.banned.isnot(True), Community.ap_deleted_at.is_(None)))
    after = _int_arg('max_id')
    cursor = query.filter(Community.id == after).first() if after is not None else None
    if cursor is not None:
        at = cursor.title.lower()
        query = query.filter((title > at) | ((title == at) & (Community.id > cursor.id)))
    rows = query.order_by(title, Community.id).limit(size + 1).all()
    return rows[:size], cursor.id if cursor is not None else None, len(rows) > size


def visible_communities(user: User):
    """The communities this server knows that the owner may see (K4), by the alpha API's community-list gates for a
    signed-in person (app.api.alpha.utils.community.get_community_list): not banned; a private one only to a member;
    local-only ones as the owner may see them; not one they are banned from, nor one on an instance or of a community
    they blocked; NSFW, NSFL and AI-generated ones only when their settings show them."""
    member_of = db.session.query(CommunityMember.community_id).filter(CommunityMember.user_id == user.id,
                                                                      CommunityMember.is_banned.isnot(True))
    query = Community.query.filter(Community.banned.isnot(True),
                                   (Community.private.isnot(True)) | Community.id.in_(member_of))
    query = without_local_only_actors(query, Community, visible=True)
    for excluded, column in ((communities_banned_from(user.id), Community.id),
                             (blocked_or_banned_instances(user.id), Community.instance_id),
                             (blocked_communities(user.id), Community.id)):
        if excluded:
            query = query.filter(column.not_in(excluded))
    for setting, column in ((user.hide_nsfw, Community.nsfw), (user.hide_nsfl, Community.nsfl),
                            (user.hide_gen_ai, Community.ai_generated)):
        if setting == 1:
            query = query.filter(column.isnot(True))
    return query


def directory_search() -> str:
    """The directory's `q` (K4), cut to its limit, without surrounding spaces."""
    return request.args.get('q', '')[:_SEARCH_LIMIT].strip()


def directory_page(user: User, size: int) -> tuple[list[Community], int | None, bool]:
    """One page of the directory (K4): the communities the owner may see, matching `q` when given, most members first
    then id, at most `size`; the community id it continues after (None for the first page); whether more remain."""
    members = func.coalesce(Community.total_subscriptions_count, 0)
    query = visible_communities(user)
    if text := directory_search():
        pattern = '%' + text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        query = query.filter(Community.title.ilike(pattern, escape='\\') | Community.name.ilike(pattern, escape='\\')
                             | Community.ap_id.ilike(pattern, escape='\\'))
    after = _int_arg('max_id')
    cursor = query.filter(Community.id == after).first() if after is not None else None
    if cursor is not None:
        count = cursor.total_subscriptions_count or 0
        query = query.filter((members < count) | ((members == count) & (Community.id < cursor.id)))
    rows = query.order_by(members.desc(), Community.id.desc()).limit(size + 1).all()
    return rows[:size], cursor.id if cursor is not None else None, len(rows) > size


def seen_community(user: User, community_id: int) -> Community | None:
    """The community `community_id` when the owner may see it (K5: K4's gates), else None (a 404)."""
    if not 0 < community_id <= _PG_INT_MAX:
        return None
    return visible_communities(user).filter(Community.id == community_id).first()


def is_joined(user: User, community: Community) -> bool:
    """Whether the owner belongs to `community` (K2 `joined`): a membership they are not banned from."""
    return db.session.query(CommunityMember.user_id).filter(CommunityMember.user_id == user.id,
                                                       CommunityMember.community_id == community.id,
                                                       CommunityMember.is_banned.isnot(True)).first() is not None


def community_posts_page(user: User, community: Community, size: int) -> tuple[list, str | None, bool]:
    """One page of a community's posts as the owner is shown them (K5), newest first, at most `size`; the `max_id` it
    continues from (None for the first page); and whether older posts remain. The inbox's paging over the Mastodon
    API's list source for the community."""
    return _posts_page(user, timelines.community_sources(community.id), size)


def media_reader_refused(user: User):
    """None when this GET of `user`'s `uploadMedia` or an upload of theirs is its owner's, with a Bearer token covering
    `write:media` (spec 2026-12-23-c2s-media-upload-design U2, U4, U10), else the refusal."""
    return owner_reader_refused(user, c2s_media.SCOPE, 'uploads')


def person_reader_refused(user: User):
    """None when this GET of one of `user`'s person reads is its owner's, with a Bearer token covering `read:statuses`
    (P5, as stage 6's K6), else the refusal."""
    return _viewer_refused(user, 'read:statuses', 'person')


def search_reader_refused(user: User):
    """None when this GET of `user`'s search is its owner's, with a Bearer token covering `read:statuses` (spec
    2026-12-24-c2s-sort-search-design R3, as the person reads' P5), else the refusal."""
    return _viewer_refused(user, 'read:statuses', 'search')


def seen_person(url) -> User | None:
    """The person the `id` argument names (P2), as this server knows them, or None: unknown here, deleted, banned, a
    community, or hidden on this storefront from a signed-in person. Never fetched."""
    found = known_actor(url) if isinstance(url, str) and url else None
    if not isinstance(found, User) or found.deleted or found.banned or hidden_here(found, True):
        return None
    return found


def person_item(owner: User, person: User) -> dict:
    """`person` as the owner reads them (P2): their names, about text, this server's copies of their picture and cover
    (M2), their page on the owner's domain, and the addresses of their posts and comments; for the owner's own person,
    the about text's Markdown too."""
    base = reader_media.reader_base(owner)
    item = {'type': 'Service' if person.bot else 'Person', 'id': person.public_url(),
            'preferredUsername': person.user_name, 'url': f'{base}/u/{person.link()}',
            'posts': person_posts_url(owner, person), 'comments': person_comments_url(owner, person)}
    if person.title:
        item['name'] = person.title
    if person.about_html and not (person.is_local() and person.ban_posts):   # as the actor document (silenced)
        item['summary'] = person.about_html
    for key, file in (('icon', person.avatar if person.avatar_id is not None else None),
                      ('image', person.cover if person.cover_id is not None else None)):
        if (image := reader_media.reader_image(file, base)) is not None:
            item[key] = image
    if person.id == owner.id:
        item['source'] = {'content': person.about or '', 'mediaType': 'text/markdown'}
    return item


def person_posts_page(user: User, person: User, size: int) -> tuple[list, str | None, bool]:
    """One page of `person`'s posts as the owner is shown them (P3), newest first: the shared listing of a person's
    posts, their profile privacy binding the owner, as the website's profile shows them to a member."""
    listing = Listing(sort='', person_id=person.id, ignore_sticky=True, profile_privacy=True)
    return _posts_page(user, [Source(post_listing(user, Restrictions(user.id), listing, KEYSET_PAGES).posts, Post)],
                       size)


def person_comments_page(user: User, person: User, size: int) -> tuple[list, str | None, bool]:
    """One page of `person`'s comments as the owner is shown them (P4), newest first."""
    listing = CommentListing(person_id=person.id, profile_privacy=True)
    replies = comment_listing(user.id, Restrictions(user.id), listing).replies.filter(PostReply.deleted == False)  # noqa: E712
    return _posts_page(user, [Source(replies, PostReply)], size)   # a deleted one is no placeholder here, as the profile


def feeds_reader_refused(user: User, scope: str):
    """None when this GET of one of `user`'s feed or topic reads is its owner's, with a Bearer token covering `scope`
    (spec 2026-12-26-c2s-feeds-topics-design G12: `read:follows` for the lists and the topic tree, `read:statuses` for
    posts), else the refusal, as K6's."""
    return _viewer_refused(user, scope, 'feeds')


def feed_posts_page(user: User, feed_id: int, size: int) -> tuple[list, str | None, bool]:
    """One page of a feed's posts as the owner is shown them (G4), as community_posts_page."""
    return _posts_page(user, timelines.feed_sources(feed_id), size)


def topic_posts_page(user: User, topic_id: int, size: int) -> tuple[list, str | None, bool]:
    """One page of a topic's posts as the owner is shown them (G6), as community_posts_page."""
    return _posts_page(user, timelines.topic_sources(topic_id), size)


def page_after() -> int | None:
    """The `max_id` a keyset list continues after (K3, G3), or None."""
    return _int_arg('max_id')


def _posts_page(user: User, sources: list, size: int) -> tuple[list, str | None, bool]:
    cursor = bound(request.args.get('max_id', ''), lambda row: readable(row, user.id))
    window = Window(max_id=cursor, since_id=None, min_id=None, limit=size + 1)
    rows = page(sources, window)
    return rows[:size], request.args['max_id'] if cursor is not None else None, len(rows) > size


TUBE_LAST_PAGE = 1000   # the website's bound (app.tube_routes.tube_grid)
_TIMELINES = {'following': timeline.following, 'local': timeline.local, 'federated': timeline.federated}


def timelines_reader_refused(user: User):
    """None when this GET of one of `user`'s timelines or Tube lists is its owner's, with a Bearer token covering
    `read:statuses` (spec 2026-12-21-c2s-timelines-read-design T8, as stage 6's K6), else the refusal."""
    return _viewer_refused(user, 'read:statuses', 'timelines')


def timeline_page(user: User, name: str, size: int) -> tuple[list, str | None, str | None]:
    """One page of Following, Local or Federated (T3, T4): the website's own entries, each folded reply in its own
    place; the `max_id` it continues from (None for the first page); and the next page's (None at the end)."""
    before = timeline.parse_cursor(request.args.get('max_id'))
    shown = _TIMELINES[name](user, before, size)
    return timeline.unfolded(shown.entries), request.args['max_id'] if before is not None else None, shown.older


def joined_posts_page(user: User, size: int) -> tuple[list, str | None, bool]:
    """One page of the posts of the communities on the owner's front page (T5), paged as a community's (K5)."""
    return _posts_page(user, timelines.front_page_sources(), size)


def page_number() -> int:
    """A numbered read's `page` (T6): from 1 to TUBE_LAST_PAGE, anything else page 1."""
    raw = request.args.get('page', '')
    number = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 4 else 1
    return number if 1 <= number <= TUBE_LAST_PAGE else 1


def tube_page(user: User, name: str, size: int) -> tuple[list, int, bool]:
    """One page of a Tube list (T6): the website's kiosk, the page's number, and whether another follows."""
    number = page_number()
    shown = tube.kiosk(user, name, number, size)
    return shown.items, number, shown.has_next and number < TUBE_LAST_PAGE


def watch_details(user: User, post: Post) -> dict:
    """What a Tube item's object also says (T7): its length, when known, and a picture this server stores a copy of. A
    picture only another server holds is left out: loading it would tell that server the reader's address."""
    details = {}
    seconds = (media_of(post) or {}).get('duration_s')
    if type(seconds) is int and seconds > 0:   # as the PeerTube and podcast objects check it: not a bool, whole
        details['duration'] = f'PT{seconds}S'
    if post.image_id is not None and (post.image.thumbnail_path or post.image.file_path):
        details['preview'] = image_object(post.image.medium_url() if post.image.thumbnail_path is None
                                          else post.image.thumbnail_url(), domain_base_url(owner_domain(user)))
    return details


# R1: the website's post sorts and their names in post_listing, in the order R4 lists them
POST_SORTS = {'hot': 'Hot', 'active': 'Active', 'new': 'New', 'old': 'Old', 'top_12h': 'TopTwelveHour',
              'top': 'TopDay', 'top_1w': 'TopWeek', 'top_1m': 'TopMonth', 'top_1y': 'TopYear', 'top_all': 'TopAll'}
COMMENT_SORTS = ('hot', 'top', 'new', 'old')   # R2: thread_replies' orders, the website's comment sorts
SEARCH_TYPES = ('posts', 'people')   # R3


def unknown(what: str):
    """The refusal of a `sort` or `type` a read does not take (R1-R3)."""
    return jsonify({'error': f'unknown {what}'}), 400


def default_comment_sort(user: User) -> str:
    """R4's `defaultSort`: the owner's comment sort setting, `hot` when unset or not one R2 takes."""
    return user.default_comment_sort if user.default_comment_sort in COMMENT_SORTS else 'hot'


def _numbered(query, size: int) -> tuple[list, int, bool]:
    number = page_number()
    rows = query.offset((number - 1) * size).limit(size + 1).all()
    return rows[:size], number, len(rows) > size and number < TUBE_LAST_PAGE


def sorted_posts_page(sort: str, size: int, community: Community | None = None) -> tuple[list, int, bool]:
    """One page of a community's posts, or of the joined communities' posts (R1), in `sort`'s order: its rows, its
    number and whether another follows. The viewer is the owner the read's refusal check named (g.oauth_user)."""
    return _numbered(timelines.sorted_posts(POST_SORTS[sort], community.id if community is not None else None), size)


def search_text() -> str:
    """Search's `q` (R3), as the directory's: cut to its limit, without surrounding spaces."""
    return directory_search()


def search_page(user: User, kind: str, size: int) -> tuple[list, int, bool]:
    """One page of search (R3): the posts or the people this server holds that the website's search finds for the
    owner, in its order; nothing for an empty query, and nothing fetched from another server."""
    text = search_text()
    if not text:
        return [], page_number(), False
    if kind == 'posts':
        listing = Listing(sort='Relevance', query=text)
        query = post_listing(user, Restrictions(user.id), listing, OFFSET_PAGES).posts
        banned = _banned_from(user)
        if banned:   # as the website's search: not the posts of a community the owner is banned from
            query = query.filter(Post.community_id.not_in(banned))
        # the full-text rank often ties, and pages by number need one order: the newest first, then by id
        query = query.order_by(desc(Post.posted_at), desc(Post.id))
    else:   # as the website's people search (instance_people), without its fallback to other servers' directories
        query = directory_people(user.id, None, signed_in=True).search(text, sort=True).order_by(
            desc(User.post_count + User.post_reply_count + User.reputation))
    return _numbered(query, size)


def tag_reader_refused(user: User):
    """None when this GET of `user`'s tag read is its owner's, with a Bearer token covering `read:statuses` (spec
    2026-12-25-c2s-links-design L5, as R3), else the refusal."""
    return _viewer_refused(user, 'read:statuses', 'tag')


def tag_name() -> str:
    """L5's `name`: without a leading `#` or surrounding spaces, in lower case as tags are kept, cut to its limit."""
    return request.args.get('name', '').strip().removeprefix('#').strip()[:_SEARCH_LIMIT].lower()


def tag_page(user: User, size: int) -> tuple[list, int, bool]:
    """One page of a tag's posts (L5): those the website's tag page shows the owner, newest first, then by id;
    nothing for a tag this server does not have, or no name."""
    name = tag_name()
    if not name:
        return [], page_number(), False
    query = post_listing(user, Restrictions(user.id), Listing(sort='New', tag=name), OFFSET_PAGES).posts
    return _numbered(query.order_by(None).order_by(desc(Post.posted_at), desc(Post.id)), size)


def comments_reader_refused(user: User):
    """None when this GET of a post's comments is its owner's, with a Bearer token covering `read:statuses` (spec
    2026-12-20-c2s-comments-read-design C5, as stage 6's K6), else the refusal."""
    return _viewer_refused(user, 'read:statuses', 'comments')


def seen_post(user: User, post_id: int) -> Post | None:
    """The post `post_id` when the owner may open it (C4: `readable`), local or remote, else None (a 404)."""
    if not 0 < post_id <= _PG_INT_MAX:
        return None
    post = db.session.get(Post, post_id)
    return post if readable(post, user.id) else None


def post_thread(user: User, post: Post, sort: str = 'old') -> list[PostReply]:
    """`post`'s comments as the owner is shown them (C2, C3), depth first, each level in `sort`'s order (R2): the web's
    thread less deleted comments and those the owner may not view, as the Mastodon API's context
    (app.mastodon.timelines.status_context). A comment whose parent is left out goes with it, as reply_tree hangs it
    from nothing."""
    shown = [reply for reply in thread_replies(post, user, Restrictions(user.id), sort, WHOLE_THREAD)
             if not reply.deleted and can_view(reply, user.id)]
    return list(_depth_first(reply_tree(shown)))


def _depth_first(entries: list[dict]):
    for entry in entries:
        yield entry['comment']
        yield from _depth_first(entry['replies'])


# The kinds the owner's notifications collection lists: every kind the website's notifications page lists (spec
# 2026-12-24-c2s-notification-kinds-design W1; 2026-12-19-c2s-notifications-read-design N3)
NOTIFICATION_KINDS = tuple(NOTIFICATION_KIND_NAMES)
FOLLOW_KINDS = (NOTIF_FOLLOW, NOTIF_FOLLOW_REQUEST)
_PG_INT_MAX = 2 ** 31 - 1


def notifications_reader_refused(user: User):
    """None when this GET of `user`'s notifications is its owner's, with a Bearer token covering `read:notifications`
    (N5), else the refusal."""
    return owner_reader_refused(user, 'read:notifications', 'notifications')


def unread_notifications_count(user: User) -> int:
    """How many of the owner's unread notifications their pages list (spec 2026-12-21-c2s-media-design M6): the kinds
    they list, through the same gate."""
    rows = Notification.query.filter(Notification.user_id == user.id, Notification.notif_type.in_(NOTIFICATION_KINDS),
                                     Notification.read.is_(False)).all()
    return len(shown(rows, user.id)) if rows else 0


def notifications_page(user: User, size: int) -> tuple[list[tuple], int | None, int | None, bool]:
    """One page of the owner's notifications (N2-N4): (notification, author, subject) for each one they may be told of,
    newest first, from at most `size` rows read; the cursor it continues from (None for the first page); the id of the
    last row read, which the next page continues after; and whether older rows remain. The page is cut before the gate
    (app.mastodon.notifications.shown) leaves any out, so a page of hidden ones still leads on."""
    value = request.args.get('max_id', '')
    after = int(value) if value.isdigit() and 0 < int(value) <= _PG_INT_MAX else None
    query = Notification.query.filter(Notification.user_id == user.id,
                                      Notification.notif_type.in_(NOTIFICATION_KINDS))
    if after is not None:
        query = query.filter(Notification.id < after)
    rows = query.order_by(Notification.id.desc()).limit(size + 1).all()
    read = rows[:size]
    return shown(read, user.id), after, read[-1].id if read else None, len(rows) > size


def messages_reader_refused(user: User):
    """None when this GET of `user`'s conversations is its owner's, with a Bearer token covering `read:statuses` (spec
    2026-12-20-c2s-messages-design M7), else the refusal."""
    return _viewer_refused(user, 'read:statuses', 'conversations')


def unread_conversations_count(user: User) -> int:
    """How many of the conversations the owner's list holds have a message to them still unread (M6), as each item's
    `unread` says."""
    unread = db.session.query(ChatMessage.conversation_id).filter(
        ChatMessage.recipient_id == user.id, ChatMessage.read.is_(False), ChatMessage.deleted.is_(False))
    return listed_conversations(user.id).filter(Conversation.id.in_(unread)).count()


def conversations_page(user: User, size: int) -> tuple[list[Conversation], int | None, bool]:
    """One page of the owner's conversations (M2), at most `size`; the conversation id it continues after (None for the
    first page); and whether more remain."""
    after = _int_arg('max_id')
    rows = conversations_after(user.id, str(after or ''), size + 1)
    return rows[:size], after, len(rows) > size


def conversation_with(user: User, url: str) -> list[Conversation]:
    """The owner's conversation with the person `url` names (M6), hidden by the owner or not: one, or none."""
    person = known_actor(url)
    found = Conversation.find_existing_conversation(recipient=person, sender=user) if isinstance(person, User) else None
    return [found] if found is not None and member_conversation(found.id) is not None else []


def messages_page(conversation: Conversation, size: int) -> tuple[list[ChatMessage], int | None, bool]:
    """One page of a conversation's messages (M4), newest first, as conversations_page."""
    after = _int_arg('max_id')
    query = conversation_messages(conversation.id)
    if after is not None:
        query = query.filter(ChatMessage.id < after)
    rows = query.order_by(ChatMessage.id.desc()).limit(size + 1).all()
    return rows[:size], after, len(rows) > size


def participant(person: User, base: str) -> dict:
    """A person as the owner's lists name them (B2, F2)."""
    item = {'type': 'Service' if person.bot else 'Person', 'id': person.public_url(),
            'preferredUsername': person.user_name, 'name': person.display_name(), 'url': person.public_url()}
    # only this server's copy of the avatar (spec 2026-12-21-c2s-media-design M4)
    if (icon := reader_media.reader_image(person.avatar if person.avatar_id is not None else None, base)) is not None:
        item['icon'] = icon
    return item


def conversation_item(user: User, conversation: Conversation) -> dict:
    """A conversation as the owner's list holds it (M3)."""
    address = conversation_url(user, conversation.id)
    item = {'type': 'OrderedCollection', 'id': address, 'first': f'{address}?page=true',
            'participants': [participant(person, reader_media.reader_base(user))
                             for person in conversation.members if person.id != user.id]}
    latest = conversation_messages(conversation.id).order_by(ChatMessage.id.desc()).first()
    if latest is not None:
        item['latest'] = message_item(user, latest)
    if unread_messages(conversation, user.id).first() is not None:
        item['unread'] = True
    if membership.member(conversation.id, user.id).state == membership.REQUEST:
        item['request'] = True
    return item


def blocked_reader_refused(user: User):
    """None when this GET of the people `user` blocks is its owner's, with a Bearer token covering `read:blocks` (spec
    2026-12-20-c2s-block-report-design B2), else the refusal."""
    return owner_reader_refused(user, 'read:blocks', 'blocks')


def blocked_page(user: User, size: int) -> tuple[list[dict], int | None, int | None, bool]:
    """One page of the people the owner blocks (B2), the latest block first; the block id it continues after (None
    for the first page), the one the next page would, and whether more remain."""
    after = _int_arg('max_id')
    query = without_hidden_here(_blocked_people(user), User, True).add_columns(UserBlock.id)
    if after is not None:
        query = query.filter(UserBlock.id < after)
    rows = query.order_by(UserBlock.id.desc()).limit(size + 1).all()
    shown = rows[:size]
    base = reader_media.reader_base(user)
    return [participant(person, base) for person, _id in shown], after, shown[-1][1] if shown else None, len(rows) > size


def message_item(user: User, message: ChatMessage) -> dict:
    """A direct message as an activity (M5). The Create has no id, as none was kept for it."""
    sender, to = message.sender.public_url(), [db.session.get(User, message.recipient_id).public_url()]
    published = ap_datetime(message.created_at)
    note = {'type': 'Note', 'id': message.ap_id, 'attributedTo': sender, 'to': to, 'published': published,
            'content': message.body_html or ''}
    if message.sender_id == user.id:
        note['source'] = {'content': message.body or '', 'mediaType': 'text/markdown'}
    files = [file for file in message.files if file.source_url]   # message_attachments' own, in its order
    if attachments := reader_media.reader_attachments(message_attachments(message), files,
                                                      reader_media.reader_base(user)):   # media M2
        note['attachment'] = attachments
    item = {'type': 'Create', 'actor': sender, 'to': to, 'published': published, 'object': note,
            'message': f'{conversation_url(user, message.conversation_id)}#{message.id}'}
    if message.recipient_id == user.id and not message.read:
        item['unread'] = True
    return item


def created_here(activity_id: str) -> dict | None:
    """The Create a C2S client made, by the id kept on its post or comment, while anyone may read that (spec §2.5)."""
    for model in (Post, PostReply):
        row = model.query.filter(model.ap_create_id == activity_id).first()
        if row is not None and row.author.is_local() and readable(row, None):
            return {'@context': default_context(), **create_activity_of(row)}
    return None
