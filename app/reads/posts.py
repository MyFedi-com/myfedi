"""Post listings: the posts a viewer is shown for one listing request, as an ordered query.

One builder, `post_listing`, for the client APIs and the website's timelines and Tube. A filter the alpha API's raw-SQL
fast path needs is written with its SQL spelling beside it, so the two stay equal.

Alpha's `get_post_list` (offset pages) and `get_post_list2` (keyset pages) disagree in places. Each disagreement is a
field of `Spelling`. Paging stays with the caller.
"""
from dataclasses import dataclass, replace
from datetime import timedelta

from sqlalchemy import and_, asc, desc, exists, or_, select, text

import app.shared.feed as shared_feed
from app.extensions import db
from app.constants import COMMUNITY_KIND_MICROBLOGS, POST_STATUS_REVIEWING, POST_TYPE_EVENT, POST_TYPE_POLL
import app.profile_privacy as profile_privacy
# The modules, not the names: each reaches this file through app.activitypub before its function is defined (import
# cycles: feed.routes, topic.routes), as in app/api/alpha/utils/post.py
import app.topic.routes as topic_routes
from app.feed_domains import shown_feed_communities
from app.local_only import found_here, unlisted_sql, without_local_only
from app.models import Community, CommunityMember, Feed, FeedItem, Post, PostBoost, Tag, Topic, User, hidden_posts, \
    read_posts, utcnow
from app.reads.viewer import Restrictions
from app.storefront import BOOST_WINDOW, boosted_top_sql, current_storefront, local_feed_sql, on_domain, \
    on_local_feed_domains
from app.utils import feed_readable_by, filtered_out_communities, recently_upvoted_posts, user_filters_home, \
    user_filters_posts
from app.visibility import listable_clause, listable_sql, visible_to_clause, visible_to_sql


@dataclass(frozen=True)
class Listing:
    """One request for a list of posts. `type` is the scope (All, Local, Popular, Subscribed, Moderating or
    ModeratorView); an All listing narrows to one community (by id or by name), a feed, a topic, an author, a set of
    authors (`person_ids`: a Mastodon home timeline's) or a hashtag (`tag`, lower case: any community the viewer may
    read; `tag_ids`: any of several). `community_ids` lists several communities as one, `boosted_by` the posts those
    people boosted. With `profile_privacy`, the profile settings of `person_id` bind the viewer. `nsfw` is '',
    'Exclude', 'Only' or 'Include'; `query` searches the full text, or the url when `search_type` is 'Url'."""
    type: str = 'All'
    sort: str = 'Hot'
    community_id: int | None = None
    community_ids: tuple[int, ...] | None = None
    community_name: str | None = None
    feed_id: int | None = None
    topic_id: int | None = None
    person_id: int | None = None
    person_ids: tuple[int, ...] | None = None
    boosted_by: tuple[int, ...] | None = None
    tag: str | None = None
    tag_ids: tuple[int, ...] | None = None
    liked_only: bool = False
    saved_only: bool = False
    ignore_sticky: bool = False
    minimum_upvotes: int | None = None
    nsfw: str = ''
    query: str = ''
    search_type: str = 'Posts'
    profile_privacy: bool = False


@dataclass(frozen=True)
class Spelling:
    """Where the alpha API's two listings disagreed when they were merged, one flag for each difference. Pick one of the
    named spellings below rather than building another; a new difference gets a field here."""
    raw_sql: bool
    languages_in_query: bool
    hides_hidden_posts: bool
    hides_polls: bool
    hides_events: bool
    hides_read_when_searching: bool
    new_sorts_by_prefix: bool
    active_needs_replies: bool
    keyset_tiebreaks: bool


OFFSET_PAGES = Spelling(raw_sql=True, languages_in_query=False, hides_hidden_posts=True,
                        hides_polls=False, hides_events=False, hides_read_when_searching=False, new_sorts_by_prefix=True,
                        active_needs_replies=False, keyset_tiebreaks=False)
"""get_post_list's."""

KEYSET_PAGES = Spelling(raw_sql=False, languages_in_query=True, hides_hidden_posts=False,
                        hides_polls=False, hides_events=True, hides_read_when_searching=True, new_sorts_by_prefix=False,
                        active_needs_replies=True, keyset_tiebreaks=True)
"""get_post_list2's, but listing polls: the C2S reads, the Mastodon API's timelines and the website's lists all
show them (the Owner, 2026-12-26; spec 2026-12-26-c2s-polls-design). Events are still left out."""

ALPHA_KEYSET_PAGES = replace(KEYSET_PAGES, hides_polls=True)
# The C2S API's reads of a community, feed, topic or the joined communities list event posts, as the website's pages
# do; the Mastodon API's keep KEYSET_PAGES, as its clients have no event
C2S_KEYSET_PAGES = replace(KEYSET_PAGES, hides_events=False)
"""get_post_list2's own: its clients show no polls, so they stay out of it."""


TOP_WINDOWS = {'Top': timedelta(days=1), 'TopDay': timedelta(days=1), 'TopHour': timedelta(hours=1),
               'TopSixHour': timedelta(hours=6), 'TopTwelveHour': timedelta(hours=12), 'TopWeek': timedelta(days=7),
               'TopMonth': timedelta(days=28), 'TopThreeMonths': timedelta(days=90),
               'TopSixMonths': timedelta(days=180), 'TopNineMonths': timedelta(days=270),
               'TopYear': timedelta(days=365), 'TopAll': None}
"""How far back each Top sort looks; None is all time. Any other sort starting 'Top' looks back a day."""


@dataclass(frozen=True)
class RawListing:
    """The fast path's WHERE criteria (joined by AND), their parameters and its ORDER BY terms."""
    criteria: tuple[str, ...]
    parameters: dict
    order_by: tuple[str, ...]


@dataclass(frozen=True)
class PostListing:
    """What `post_listing` answers. `posts` is filtered and ordered, except by a boosted sort: the caller, who
    knows the page, orders by `sticky_columns`, then `boosted` (its rank column and the columns that break its
    ties). `fast` is the raw-SQL fast path when the request allows one and the spelling asks for it, else None.
    `content_filters` are the viewer's keyword filters, `read_post_ids` the posts they read."""
    posts: object
    boosted: tuple | None
    sticky_columns: tuple
    content_filters: dict
    read_post_ids: tuple
    fast: RawListing | None


class _Builder:
    """The query and its raw-SQL twin, built side by side.

    Every filter that has a raw-SQL spelling goes through `where`, so the two stay equal. `fast` turns off for a
    narrowed listing, a full-text search or a liked or saved list, which have no raw-SQL form; `instance_stickies` holds
    only for an unnarrowed listing.
    """

    def __init__(self, spelling: Spelling):
        self.spelling = spelling
        self.posts = None
        self.criteria = []
        self.parameters = {}
        self.order_sql = []
        self.fast = True
        self.instance_stickies = True

    def where(self, clause, sql: str | None = None, **parameters):
        """Filter the query by `clause` and the fast path by `sql`, its equal; without `sql` only the query changes."""
        self.posts = self.posts.filter(clause)
        self.sql(sql, **parameters)

    def sql(self, criterion: str | None, **parameters):
        """Add a criterion to the raw-SQL twin alone, for a filter the query already has another way."""
        if criterion:
            self.criteria.append(criterion)
        self.parameters.update(parameters)

    def narrowed(self):
        """Call it when the listing is narrowed: no fast path, and instance stickies no longer go first."""
        self.fast = False
        self.instance_stickies = False

    def order(self, clause, sql: str, tiebreak: bool):
        """Order both twins; `tiebreak` adds the id last where the spelling pages by keyset."""
        self.posts = self.posts.order_by(clause)
        self.order_sql.append(sql)
        if tiebreak and self.spelling.keyset_tiebreaks:
            self.posts = self.posts.order_by(clause, desc(Post.id))


def post_listing(user: User | None, restrictions: Restrictions, listing: Listing, spelling: Spelling,
                 named_community=None) -> PostListing:
    """The posts `user` (None: nobody signed in) is shown for `listing`, without what `restrictions` hides.

    `named_community` is the clause picking the community `listing.community_name` names (scoped by its ap_domain),
    which the caller builds: tests/test_local_name_lookups.py pins every name lookup to the function it is in."""
    b = _Builder(spelling)
    user_id = user.id if user else None
    signed_in = user_id is not None
    content_filters, by_author = _scope(b, user_id, restrictions, listing, named_community)
    if listing.profile_privacy and listing.person_id:
        _profile_privacy(b, listing.person_id, user_id)
    profile_listing = by_author or bool(user and (listing.liked_only or listing.saved_only))
    own_id = user_id if signed_in and listing.person_id == user_id else None
    _visible(b, user_id, own_id, restrictions, profile_listing)
    if listing.query:
        b.instance_stickies = False
        if listing.search_type == 'Url':
            b.where(Post.url.ilike(f'%{listing.query}%'), 'p.url ILIKE :url_query', url_query=f'%{listing.query}%')
        else:
            b.fast = False
            b.posts = b.posts.search(listing.query, sort=listing.sort == 'Relevance').filter(Post.indexable == True)
    if user:
        read_post_ids = _viewer_filters(b, user, listing)
    else:
        read_post_ids = ()
        _nsfw(b, listing.nsfw)
    if listing.minimum_upvotes:
        # `Post.score`, not `Post.up_votes - Post.down_votes`: the score is what the raw SQL reads and every Top sort
        # orders by, so the same request cannot answer differently depending on which path served it
        b.where(Post.score >= listing.minimum_upvotes, 'score >= :minimum_upvotes',
                minimum_upvotes=listing.minimum_upvotes)
    sticky_columns = ()
    if (listing.community_id or listing.community_name) and not listing.ignore_sticky:
        b.order(desc(Post.sticky), 'sticky DESC', tiebreak=False)
        sticky_columns += (Post.sticky,)
    if b.instance_stickies and not listing.ignore_sticky:
        b.order(desc(Post.instance_sticky), 'instance_sticky DESC', tiebreak=False)
        sticky_columns += (Post.instance_sticky,)
    boosted = _sort(b, listing.sort)
    if spelling.hides_polls:
        b.posts = b.posts.filter(Post.type != POST_TYPE_POLL)
    if spelling.hides_events:   # change when events are supported
        b.posts = b.posts.filter(Post.type != POST_TYPE_EVENT)
    fast = RawListing(tuple(b.criteria), b.parameters, tuple(b.order_sql)) if spelling.raw_sql and b.fast else None
    return PostListing(b.posts, boosted, sticky_columns, content_filters, read_post_ids, fast)


SCOPES_WITH_INSTANCE_STICKIES = ('Local', 'Popular', 'Subscribed', 'ModeratorView', 'Moderating')


def _scope(b: _Builder, user_id, restrictions: Restrictions, listing: Listing, named_community) -> tuple[dict, bool]:
    """The listing's scope: the base query, its blocks and its raw-SQL criteria. Answers the viewer's keyword filters
    for the views (none for a scope that has none), and whether it is an author's listing (a profile listing)."""
    r = restrictions
    # The fast path's blocks hold for every scope (but a domain block, for a moderator's listings); the query's are each
    # scope's own, below.
    if r.blocked_person_ids:
        b.sql('p.user_id NOT IN :blocked_person_ids', blocked_person_ids=tuple(r.blocked_person_ids))
    if r.blocked_community_ids:
        b.sql('community_id NOT IN :blocked_community_ids', blocked_community_ids=tuple(r.blocked_community_ids))
    if r.blocked_domain_ids and listing.type not in ('ModeratorView', 'Moderating'):
        b.sql('(p.domain_id is null OR p.domain_id NOT IN :blocked_domain_ids)',
              blocked_domain_ids=tuple(r.blocked_domain_ids))
    if r.blocked_instance_ids:
        b.sql('c.instance_id NOT IN :blocked_instance_ids AND p.instance_id NOT IN :blocked_instance_ids',
              blocked_instance_ids=tuple(r.blocked_instance_ids))
    if r.read_language_ids:
        b.sql('(p.language_id IN :read_language_ids OR p.language_id is null)',
              read_language_ids=tuple(r.read_language_ids))

    published = (Post.deleted == False, Post.status > POST_STATUS_REVIEWING)
    person = Post.user_id.not_in(r.blocked_person_ids)
    community = Post.community_id.not_in(r.blocked_community_ids)
    domain = or_(Post.domain_id == None, Post.domain_id.not_in(r.blocked_domain_ids))
    instance = Post.instance_id.not_in(r.blocked_instance_ids)
    community_instance = Community.instance_id.not_in(r.blocked_instance_ids)

    def in_communities(*clauses):
        """Every block, joined to the post's community and narrowed by `clauses`."""
        # a banned community lists nothing, as the raw-SQL path has it (c.banned = FALSE)
        return Post.query.filter(*published, person, community, domain, instance). \
            join(Community, Community.id == Post.community_id).filter(*clauses, community_instance,
                                                                      Community.banned.isnot(True))

    def by_membership(blocks, *membership):
        return Post.query.filter(*published, *blocks). \
            join(CommunityMember, Post.community_id == CommunityMember.community_id). \
            filter(CommunityMember.user_id == user_id, *membership). \
            join(Community, Community.id == CommunityMember.community_id).filter(community_instance)

    content_filters, profile_listing = {}, False
    # a community named is the listing whatever the scope, as in Lemmy: its apps ask a community's page with their
    # current scope (Jerboa: type_=Subscribed&community_id=...)
    if listing.community_name or listing.community_id or listing.community_ids:
        b.narrowed()
        # a scope's listing (Local, Subscribed, ...) still puts the instance stickies after the community's own
        b.instance_stickies = listing.type in SCOPES_WITH_INSTANCE_STICKIES
        b.posts = in_communities(named_community if listing.community_name else
                                 Community.id.in_(listing.community_ids) if listing.community_ids else
                                 Community.id == listing.community_id)
        content_filters = user_filters_posts(user_id) if user_id else {}
    elif listing.type == 'Local':
        b.posts = Post.query.filter(*published, person, domain, community). \
            join(Community, Community.id == Post.community_id).filter(Community.ap_id == None). \
            filter(on_local_feed_domains(Community))
        b.sql(f'c.ap_id is null AND {local_feed_sql()}')
    elif listing.type == 'Popular':
        b.posts = in_communities(Community.show_popular == True, Post.score > 100)
        b.sql('score > 100')
        b.sql('show_popular is true')
    elif listing.type == 'Subscribed' and user_id is not None:
        b.posts = by_membership((person, community, domain, instance), CommunityMember.is_banned == False)
        b.sql('community_id IN (SELECT community_id FROM community_member WHERE user_id = :user_id AND '
              'is_banned = FALSE)', user_id=user_id)
    elif listing.type in ('ModeratorView', 'Moderating') and user_id is not None:
        b.posts = by_membership((person, community, instance), CommunityMember.is_moderator == True)   # no domain block here
        b.sql('community_id IN (SELECT community_id FROM community_member WHERE user_id = :user_id AND '
              'is_moderator = TRUE)', user_id=user_id)
    elif listing.feed_id:
        b.narrowed()
        b.posts = in_communities(Community.id.in_(_feed_community_ids(listing.feed_id, user_id)))
        content_filters = user_filters_posts(user_id) if user_id else {}
    elif listing.topic_id:
        b.narrowed()
        b.posts = in_communities(Community.id.in_(_topic_community_ids(listing.topic_id)))
        content_filters = user_filters_posts(user_id) if user_id else {}
    elif listing.tag:
        # not only the communities shown in All, which leaves out a microblogs community, where most hashtags are
        # written
        b.narrowed()
        b.posts = in_communities(Post.tags.any(and_(Tag.name == listing.tag, Tag.banned == False)))
        content_filters = user_filters_posts(user_id) if user_id else {}
    elif listing.tag_ids is not None:
        b.narrowed()
        b.posts = in_communities(Post.tags.any(and_(Tag.id.in_(listing.tag_ids), Tag.banned == False)))
        content_filters = user_filters_posts(user_id) if user_id else {}
    elif listing.boosted_by is not None:
        b.narrowed()
        boosts = select(PostBoost.post_id).where(PostBoost.user_id.in_(listing.boosted_by or (0,)))
        b.posts = in_communities(Post.id.in_(boosts))
    elif listing.person_id or listing.person_ids is not None:
        # one author's posts are shown with no block on the author; a set of authors still leaves out whom the viewer
        # blocked
        b.narrowed()
        profile_listing = True
        authors = (Post.user_id == listing.person_id,) if listing.person_id else \
            (Post.user_id.in_(listing.person_ids), person)
        b.posts = Post.query.filter(*published, community, domain, instance, *authors). \
            join(Community, Community.id == Post.community_id).filter(community_instance)
    elif listing.query:
        # a search is not the front page: a microblogs community, which the front page leaves out, is searched too
        b.posts = in_communities()
        content_filters = user_filters_home(user_id) if user_id else {}
    else:
        b.posts = in_communities(Community.show_all == True)
        b.sql('show_all is true')
        content_filters = user_filters_home(user_id) if user_id else {}
    return content_filters, profile_listing


def _profile_privacy(b: _Builder, person_id: int, user_id):
    """Leave out the posts of `person_id` that their profile does not show the viewer: a filter on that author alone,
    so it holds whichever scope the listing has, and on the raw-SQL path too."""
    person = db.session.get(User, person_id)
    if person is not None and (hidden := profile_privacy.hidden_posts_clause(person, user_id)) is not None:
        b.where(hidden, '(p.user_id != :profile_person_id OR p.community_id IN (SELECT id FROM community WHERE '
                        'kind = :profile_microblogs_kind AND ap_id IS NULL))',
                profile_person_id=person_id, profile_microblogs_kind=COMMUNITY_KIND_MICROBLOGS)


def _feed_community_ids(feed_id: int, user_id) -> list[int]:
    """The communities of the feed `feed_id`, and of its children when it shows their posts. A private feed is refused
    to anybody but its owner, with the answer for an id nobody holds. One hidden here lists no posts."""
    feed = found_here(Feed, feed_id)
    if feed is None or not feed_readable_by(feed, user_id):
        raise Exception('feed not found')
    feed_ids = shared_feed.get_all_child_feed_ids(feed) if feed.show_posts_in_children else [feed.id]
    community_ids = []
    for fid in feed_ids:
        items = FeedItem.query.filter_by(feed_id=fid).join(Community, Community.id == FeedItem.community_id)
        for item in shown_feed_communities(items, user_id is not None):
            community_ids.append(item.community_id)
    return community_ids


def _topic_community_ids(topic_id: int) -> list[int]:
    """The communities of the topic `topic_id`, and of its children when it shows their posts."""
    topic = db.session.get(Topic, topic_id)
    if not topic:
        raise Exception('topic not found')
    topic_ids = topic_routes.get_all_child_topic_ids(topic) if topic.show_posts_in_children else [topic.id]
    return [community.id for tid in topic_ids for community in Community.query.filter(Community.topic_id == tid)]


def _visible(b: _Builder, user_id, own_id, restrictions: Restrictions, profile_listing: bool):
    """Private communities, post visibility, local-only posts and the domain's NSFW and NSFL switches. A listing shows
    public posts only; a profile listing (by person, saved, liked) shows what the viewer may see instead. `own_id` is
    the viewer when the listing is of their own posts, which no switch hides."""
    signed_in = user_id is not None
    private_ids = restrictions.private_community_ids
    b.posts = b.posts.filter(or_(Community.private == False, Community.id.in_(private_ids)))
    # Always a private-community criterion: an anonymous caller is a member of none, and leaving it out would hand them
    # every private community's posts
    if private_ids:
        b.sql('(c.private is false OR community_id IN :private_community_ids)',
              private_community_ids=tuple(private_ids))
    else:
        b.sql('c.private is false')
    if profile_listing:
        b.where(visible_to_clause(Post, user_id), visible_to_sql('p'), visibility_viewer_id=user_id)
    else:
        b.where(listable_clause(Post), listable_sql('p'))
    b.posts = without_local_only(b.posts, Post, visible=signed_in, author_id=own_id)
    # asked only of a caller with a fast path: it reads the database
    if b.spelling.raw_sql:
        b.sql(f"NOT {unlisted_sql('p', Post, signed_in, own_id)}")
    if b.spelling.languages_in_query and restrictions.read_language_ids:
        b.posts = b.posts.filter(or_(Post.language_id.in_(restrictions.read_language_ids), Post.language_id == None))


def _viewer_filters(b: _Builder, user: User, listing: Listing) -> tuple:
    """A signed-in viewer's own lists and settings. Answers the ids of the posts they read (none for a liked or saved
    list, which shows them all)."""
    user_id = user.id
    read_post_ids = ()
    if listing.liked_only:
        b.narrowed()
        b.posts = b.posts.filter(Post.id.in_(recently_upvoted_posts(user_id)), Post.user_id != user_id)
    elif listing.saved_only:
        b.narrowed()
        saved = tuple(db.session.execute(text('SELECT post_id FROM "post_bookmark" WHERE user_id = :user_id'),
                                         {'user_id': user_id}).scalars())
        b.posts = b.posts.filter(Post.id.in_(saved))
    else:
        read_post_ids = tuple(db.session.execute(
            text('SELECT read_post_id FROM "read_posts" WHERE user_id = :user_id'), {'user_id': user_id}).scalars())
        if user.ignore_bots == 1:
            b.where(Post.from_bot == False, 'from_bot = false')
        if user.ignore_reposters == 1:
            b.where(Post.from_reposter == False, 'from_reposter = false')
        if user.hide_nsfl == 1:
            b.where(Post.nsfl == False, 'p.nsfl = false')
        if listing.nsfw == '' and user.hide_nsfw == 1:
            b.where(Post.nsfw == False, 'p.nsfw = false')
        else:
            _nsfw(b, listing.nsfw, default='Include')
        if user.hide_gen_ai == 1:
            b.where(Post.ai_generated == False, 'p.ai_generated = false')
        if user.hide_read_posts and (not listing.query or b.spelling.hides_read_when_searching):
            rp = read_posts.alias()
            b.posts = b.posts.filter(~exists().where(and_(rp.c.user_id == user_id, rp.c.read_post_id == Post.id)))
            if read_post_ids:
                b.sql('p.id NOT IN :read_post_ids', read_post_ids=read_post_ids)
        if b.spelling.hides_hidden_posts and not listing.query:
            hidden_ids = tuple(db.session.execute(
                text('SELECT hidden_post_id FROM "hidden_posts" WHERE user_id = :user_id'),
                {'user_id': user_id}).scalars())
            if hidden_ids:
                hp = hidden_posts.alias()
                b.where(~exists().where(and_(hp.c.user_id == user_id, hp.c.hidden_post_id == Post.id)),
                        'p.id NOT IN :hidden_post_ids', hidden_post_ids=hidden_ids)
    filtered_out = filtered_out_communities(user)
    if filtered_out:
        b.where(Post.community_id.not_in(filtered_out), 'community_id NOT IN :filtered_out_community_ids',
                filtered_out_community_ids=tuple(filtered_out))
    return read_post_ids


def _nsfw(b: _Builder, nsfw: str, default: str = 'Exclude'):
    """The request's NSFW choice. Asking nothing ('') means `default`: Exclude for nobody signed in (a fresh client's
    first listing), Include for a viewer, whose own hide_nsfw setting has already had its say."""
    if (nsfw or default) == 'Exclude':
        b.where(Post.nsfw == False, 'p.nsfw = false')
    elif nsfw == 'Only':
        b.where(Post.nsfw == True, 'p.nsfw = true')


def _sort(b: _Builder, sort: str) -> tuple | None:
    """Orders by `sort`. A boosted sort (Hot, Scaled) is left for the caller to order and answers (rank column, the
    columns that break its ties); Relevance is the full-text search's own order; an unknown sort orders nothing."""
    if sort == 'Hot':
        return Post.ranking, (Post.posted_at,)
    if sort.startswith('Top'):
        window = TOP_WINDOWS.get(sort, timedelta(days=1))
        if window is not None:
            since = utcnow() - window
            b.where(Post.posted_at > since, 'posted_at > :top_threshold', top_threshold=since)
        b.order(desc(Post.score), 'score DESC', tiebreak=sort in TOP_WINDOWS)
    elif sort == 'New' or (b.spelling.new_sorts_by_prefix and sort.startswith('New')):
        b.order(desc(Post.posted_at), 'posted_at DESC', tiebreak=True)
    elif sort == 'Scaled':
        b.where(Post.ranking_scaled != None, 'ranking_scaled IS NOT NULL')
        b.where(Post.from_bot == False, 'from_bot = false')
        return Post.ranking_scaled, (Post.ranking, Post.posted_at)
    elif sort == 'Active':
        b.where(Post.last_active != None, 'p.last_active is not null')
        if b.spelling.active_needs_replies:
            b.where(Post.reply_count > 0)
        b.order(desc(Post.last_active), 'p.last_active DESC', tiebreak=True)
    elif sort.startswith('Old'):
        b.order(asc(Post.posted_at), 'posted_at ASC', tiebreak=False)
    return None


FAST_COLUMNS = """p.id as post_id,
                    p.user_id, p.domain_id, p.instance_id,
                    p.status, p.deleted, p.deleted_by,
                    p.type, p.nsfw, p.nsfl, p.sticky, p.instance_sticky, p.ai_generated,
                    p.from_bot, p.created_at, p.posted_at, p.last_active,
                    p.up_votes, p.down_votes, p.ranking, p.ranking_scaled, p.score,
                    p.reply_count, p.language_id,
                    c.id as community_id, c.show_all, c.show_popular, c.instance_id as community_instance_id,
                    c.nsfw as community_nsfw, c.banned as community_banned,
                    c.private, c.ap_id as community_ap_id, c.name as community_name, c.ap_domain"""


def fast_post_ids(listing: PostListing) -> list[int]:
    """The ids of the first thousand posts of `listing`, in order, through its raw-SQL fast path."""
    raw = listing.fast
    parameters = dict(raw.parameters)
    from_where = 'FROM post p JOIN community c ON c.id = p.community_id WHERE p.deleted = FALSE AND p.status > 0 AND ' \
                 'c.banned = FALSE AND ' + ' AND '.join(raw.criteria)
    if listing.boosted:     # read tier by tier, so that ix_post_feed_hot still serves each read
        rank, tail = listing.boosted
        sql, boost_parameters = boosted_top_sql('p.id AS post_id', 't.post_id', from_where, rank.key,
                                                tuple(column.key for column in tail), BOOST_WINDOW,
                                                tuple(column.key for column in listing.sticky_columns))
        parameters.update(boost_parameters)
    else:
        sql = f'SELECT {FAST_COLUMNS} {from_where}'
        # Relevance and an unknown sort order nothing, and an empty ORDER BY is a syntax error
        if raw.order_by:
            sql += ' ORDER BY ' + ', '.join(raw.order_by)
        sql += ' LIMIT 1000'
    return db.session.execute(text(sql), parameters).scalars().all()
