from datetime import timedelta, timezone
from random import randint

import flask
from flask import redirect, url_for, flash, request, make_response, current_app, abort, g
from flask_babel import _
from flask_login import current_user
from sqlalchemy import asc, desc, or_, text

from app import constants, ui
from app.extensions import db, limiter
from app.branding import current_branding
from app.community.live import live_posts
from app.constants import POST_STATUS_REVIEWING
# The module, not the name: app.feed.routes reaches this file through
# app.activitypub before get_all_child_feed_ids is defined (import cycle: feed.routes)
import app.feed.routes as feed_routes
from app.inoculation import inoculation
from app.models import Post, Community, Tag, post_tag, Topic, FeedItem, Feed, FeaturedTag, FollowedTag
from app.federation_urls import domain_site_name
from app.storefront import boosted_order_by, current_storefront, site_page_base, storefront_link, storefront_url
from app.tag import bp
# The module, not the name: app.topic.routes reaches this file through
# app.activitypub before get_all_child_topic_ids is defined (import cycle: topic.routes)
import app.topic.routes as topic_routes
from app.local_only import local_only_visible_rss, without_local_only
from app.visibility import listable_clause
from app.page_meta import page_description, tag_context
from app.utils import render_template, permission_required, user_filters_posts, blocked_or_banned_instances, \
    blocked_users, \
    blocked_domains, feed_entry_body, \
    blocked_communities, login_required, moderating_communities_ids, community_membership_private, \
    login_required_if_private_instance, feed_readable_by, refuse_if_private_instance, as_rss_reader, utcnow, back, recently_upvoted_posts
from app.rss_extras import RSSFeed


from app.permissions import user_access
from app.shared import featured
from app.reads import discovery

# The front page's sorts (app/templates/_home_nav.html); each top_* sort keeps the posts of its window only
TOP_WINDOWS = {'top_1h': timedelta(hours=1), 'top_6h': timedelta(hours=6), 'top_12h': timedelta(hours=12),
               'top': timedelta(days=1), 'top_1w': timedelta(days=7), 'top_1m': timedelta(days=28),
               'top_1y': timedelta(days=365), 'top_all': None}
TAG_SORTS = ('hot', 'new', 'live', 'old', 'active', 'scaled', *TOP_WINDOWS)


def tag_sort(requested: str | None) -> str:
    """The sort a tag page uses: the one asked for, else the viewer's default as the front page takes it, else hot."""
    if requested in TAG_SORTS:
        return requested
    default = current_user.default_sort if current_user.is_authenticated else None
    return default if default in TAG_SORTS else 'hot'


def sort_tag_posts(posts, sort: str):
    """`posts` ordered, and narrowed, as get_deduped_post_ids orders and narrows the front page for `sort`. The id
    ends every order so that a page boundary falls in the same place on each request."""
    if sort == 'hot':
        return posts.order_by(*boosted_order_by(Post.ranking, (Post.posted_at,)))
    if sort == 'scaled':
        posts = posts.filter(Post.from_bot == False)    # ranking_scaled is NOT NULL, so no test for null here
        return posts.order_by(*boosted_order_by(Post.ranking_scaled, (Post.ranking, Post.posted_at)))
    if sort in TOP_WINDOWS:
        if TOP_WINDOWS[sort] is not None:
            posts = posts.filter(Post.posted_at > utcnow() - TOP_WINDOWS[sort])
        return posts.order_by(desc(Post.score), desc(Post.id))
    if sort == 'old':
        return posts.order_by(asc(Post.posted_at), asc(Post.id))
    if sort == 'active':
        return posts.filter(Post.reply_count > 0).order_by(desc(Post.last_active), desc(Post.id))
    return posts.order_by(desc(Post.posted_at), desc(Post.id))    # new, and live's first page


def tag_post_query(tag: Tag, category: str = '', category_id: int | None = None, notes: bool = False):
    """The posts a tag page lists for the current viewer, unordered: (query, content_filters). `notes`: microblog
    notes too (Post.private, their marker), as the modern tag page lists them (owner 2026-12-12; spec
    2026-12-12-tag-and-server-discovery-design.md TD4); the classic page and the RSS feed leave them out."""
    posts = Post.query.join(Community, Community.id == Post.community_id). \
        join(post_tag, post_tag.c.post_id == Post.id).filter(post_tag.c.tag_id == tag.id). \
        filter(Community.banned == False, Post.deleted == False, Post.status > POST_STATUS_REVIEWING,
               listable_clause(Post))
    if not notes:
        posts = posts.filter(Post.private == False)
    posts = without_local_only(posts, Post)

    if current_user.is_anonymous or current_user.ignore_bots == 1:
        posts = posts.filter(Post.from_bot == False)

    if current_user.is_authenticated:
        if current_user.ignore_reposters == 1:
            posts = posts.filter(Post.from_reposter == False)
        domains_ids = blocked_domains(current_user.id)
        if domains_ids:
            posts = posts.filter(or_(Post.domain_id.not_in(domains_ids), Post.domain_id == None))
        instance_ids = blocked_or_banned_instances(current_user.id)
        if instance_ids:
            posts = posts.filter(or_(Post.instance_id.not_in(instance_ids), Post.instance_id == None))
        community_ids = blocked_communities(current_user.id)
        if community_ids:
            posts = posts.filter(Post.community_id.not_in(community_ids))
        # filter blocked users
        blocked_accounts = blocked_users(current_user.id)
        if blocked_accounts:
            posts = posts.filter(Post.user_id.not_in(blocked_accounts))
        content_filters = user_filters_posts(current_user.id)
        posts = posts.filter(or_(Community.private == False, Community.id.in_(community_membership_private(current_user.id))))
    else:
        posts = posts.filter(Community.private == False)
        content_filters = {}

    community_ids = []
    if category and category == 'community' and category_id:
        posts = posts.filter(Post.community_id == category_id)
    elif category and category == 'topic' and category_id:
        topic = db.session.get(Topic, category_id) or abort(404)
        # get posts from communities in that topic
        if topic.show_posts_in_children:  # include posts from child topics
            topic_ids = topic_routes.get_all_child_topic_ids(topic)
        else:
            topic_ids = [topic.id]

        community_ids = db.session.execute(
            text('SELECT id FROM community WHERE banned is false AND topic_id IN :topic_ids'),
            {'topic_ids': tuple(topic_ids)}).scalars()

        posts = posts.filter(Post.community_id.in_(community_ids))

    elif category and category == 'feed' and category_id:
        feed = db.session.get(Feed, category_id) or abort(404)
        # D1394. The id comes from the query string and this route takes no
        # login, so a private feed answered here with the posts of the
        # communities inside it -- a readout of its membership, which
        # `/f/<its name>` refuses. Unreadable gets the same 404 as absent.
        if not feed_readable_by(feed, current_user.id if current_user.is_authenticated else None):
            abort(404)
        # get the feed_ids
        if feed.show_posts_in_children:  # include posts from child feeds
            feed_ids = feed_routes.get_all_child_feed_ids(feed)
        else:
            feed_ids = [feed.id]

        # for each feed get the community ids (FeedItem) in the feed
        # used for the posts searching
        for fid in feed_ids:
            for item in FeedItem.query.filter_by(feed_id=fid).all():
                community_ids.append(item.community_id)

        posts = posts.filter(Post.community_id.in_(community_ids))

    return posts, content_filters


@bp.route('/tag/<tag>', methods=['GET'])
@login_required_if_private_instance
def show_tag(tag):
    page = request.args.get('page', 1, type=int)
    category = request.args.get('category', '')
    category_id = request.args.get('category_id', type=int)
    sort = tag_sort(request.args.get('sort'))
    # Live is the first page of New, kept current by live_feed.js; its fragment takes no category filter
    live = sort == 'live' and current_user.is_authenticated and page == 1 and not category
    if sort == 'live' and not live:
        sort = 'new'

    tag = Tag.query.filter(Tag.name == tag.lower()).first()
    if tag:
        posts, content_filters = tag_post_query(tag, category, category_id, notes=ui.is_modern())
        posts = sort_tag_posts(posts, sort)

        # pagination
        posts = posts.paginate(page=page, per_page=50, error_out=False)
        live_cursor = max((post.id for post in posts.items), default=0) if live else 0
        # tag.name, not tag: `tag` is the Tag row from the lookup above, and the
        # URL builder has nothing but str() for a model -- which wrote
        # /tag/%3CTag%201%3E into both links and made page 2 unreachable.
        next_url = url_for('tag.show_tag', tag=tag.name, page=posts.next_num, sort='new' if live else sort,
                           category=category, category_id=category_id) if posts.has_next else None
        prev_url = url_for('tag.show_tag', tag=tag.name, page=posts.prev_num, sort=sort,
                           category=category, category_id=category_id) if posts.has_prev and page != 1 else None

        # The tag's own URL, with the page but none of the sort and filter options, so search engines see one page per
        # tag (and per page of it) instead of a duplicate for every option.
        canonical = site_page_base() + url_for('tag.show_tag', tag=tag.name, page=page if page > 1 else None)

        return render_template('tag/tag.html', tag=tag, title=tag.name, posts=posts, canonical=canonical,
                               description=page_description('', tag_context(tag.display_as or tag.name)),
                               POST_TYPE_IMAGE=constants.POST_TYPE_IMAGE, POST_TYPE_LINK=constants.POST_TYPE_LINK,
                               POST_TYPE_VIDEO=constants.POST_TYPE_VIDEO,
                               next_url=next_url, prev_url=prev_url, sort=sort, live=live, live_cursor=live_cursor,
                               content_filters=content_filters, category=category, category_id=category_id,
                               moderated_community_ids=moderating_communities_ids(current_user.get_id()),
                               recently_upvoted=recently_upvoted_posts(current_user.id)
                               if current_user.is_authenticated else [],
                               rss_feed=f"{storefront_url()}/tag/{tag.name}/feed",
                               following_tag=current_user.is_authenticated and db.session.get(
                                   FollowedTag, (current_user.id, tag.id)) is not None,
                               featuring_tag=current_user.is_authenticated and FeaturedTag.query.filter_by(
                                   user_id=current_user.id, tag_id=tag.id).first() is not None,
                               rss_feed_name=f"#{tag.display_as} on {current_branding().name}",
                               inoculation=inoculation[randint(0, len(inoculation) - 1)] if g.site.show_inoculation_block else None,
                               )
    else:
        abort(404)


@bp.route('/tag/<tag>/live_posts', methods=['GET'])
@login_required
@limiter.limit('12/minute', key_func=lambda: f'live:{current_user.id}:tag:{request.view_args["tag"].lower()}')
def tag_live_posts(tag):
    """New teasers for a tag page's Live view, filtered for the viewer exactly as the page is. `after` is the newest
    Post.id the page already has; 204 when nothing is new. The client advances its cursor from X-Live-Cursor, not
    from the teasers, because a keyword filter can hide every one of them."""
    tag = Tag.query.filter(Tag.name == tag.lower()).first() or abort(404)
    after = request.args.get('after', type=int)
    if after is None:
        abort(400)

    posts_query, content_filters = tag_post_query(tag, notes=ui.is_modern() and ui.page_is_modern())
    posts = live_posts(posts_query, after)
    if not posts:
        return '', 204

    response = make_response(render_template(
        'community/_live_posts.html', posts=posts, sort='new', content_filters=content_filters,
        POST_TYPE_IMAGE=constants.POST_TYPE_IMAGE, POST_TYPE_LINK=constants.POST_TYPE_LINK,
        POST_TYPE_VIDEO=constants.POST_TYPE_VIDEO,
        moderated_community_ids=moderating_communities_ids(current_user.get_id())))
    response.headers['X-Live-Cursor'] = str(max(post.id for post in posts))
    return response


@bp.route('/tag/<tag>/feed', methods=['GET'])
@refuse_if_private_instance
@as_rss_reader
def show_tag_rss(tag):
    tag = Tag.query.filter(Tag.name == tag.lower()).first()
    if tag:
        posts = Post.query.join(Community, Community.id == Post.community_id). \
            join(post_tag, post_tag.c.post_id == Post.id).filter(post_tag.c.tag_id == tag.id). \
            filter(Community.banned == False, Post.deleted == False, Post.status > POST_STATUS_REVIEWING,
                   Post.private == False, listable_clause(Post))
        posts = without_local_only(posts, Post, visible=local_only_visible_rss())

        if current_user.is_anonymous or current_user.ignore_bots == 1:
            posts = posts.filter(Post.from_bot == False)
        posts = posts.filter(Community.private == False)
        posts = posts.order_by(desc(Post.posted_at)).limit(20).all()

        server_url = storefront_url()   # the visitor's storefront
        image =  f"{server_url}{current_branding().logo_152}" if current_branding().logo_152 \
                          else f"{server_url}/static/images/apple-touch-icon.png"
        feed = RSSFeed(title = f'#{tag.display_as} on {domain_site_name(current_storefront(), g.site)}',
                       link = f"{server_url}/tag/{tag.name}",
                       description = ' ',
                       logo = image,
                       self_link = f"{server_url}/tag/{tag.name}/feed"
                     )

        if language := request.args.get('lang'):    # filter by language
            posts = [post for post in posts if post.language_code() == language]

        response = make_response(feed.create_feed(posts, server_url))
        response.headers.set('Content-Type', 'application/rss+xml')
        return response
    else:
        abort(404)


@bp.route('/tags', methods=['GET'])
@login_required_if_private_instance
def tags():
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '')

    tags = Tag.query.filter_by(banned=False)
    if search != '':
        tags = tags.filter(Tag.name.ilike(f'%{search}%'))
    tags = tags.order_by(desc(Tag.post_count).nulls_last(), Tag.name)   # the name settles ties, so no tag is on two pages or on none
    tags = tags.paginate(page=page, per_page=100, error_out=False)

    ban_visibility_permission = False

    if user_access('manage blocklists', current_user.get_id()):
        ban_visibility_permission = True

    next_url = url_for('tag.tags', page=tags.next_num) if tags.has_next else None
    prev_url = url_for('tag.tags', page=tags.prev_num) if tags.has_prev and page != 1 else None

    extra = {}
    if ui.is_modern():
        # the modern directory (spec 2026-12-12-tag-and-server-discovery-design.md TD5): followed and trending first
        viewer = current_user if current_user.is_authenticated else None
        extra = dict(followed_tags=discovery.followed_tags(viewer) if viewer else [],
                     trending_tags=discovery.trending_tags(viewer, 0, discovery.TRENDING_PAGE) if page == 1 else [])
    return render_template('tag/tags.html', title='All known tags', tags=tags,
                           next_url=next_url, prev_url=prev_url, search=search,
                           ban_visibility_permission=ban_visibility_permission, **extra)


@bp.route('/tags/banned', methods=['GET'])
@login_required
def tags_blocked_list():
    if not current_user.trustworthy():
        abort(404)

    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '')

    tags = Tag.query.filter_by(banned=True)
    if search != '':
        tags = tags.filter(Tag.name.ilike(f'%{search}%'))
    tags = tags.order_by(Tag.name)
    tags = tags.paginate(page=page, per_page=100, error_out=False)

    # tag.tags_blocked_list, not tag.tags: these were copied from tags() and
    # never re-pointed, so page 2 of the banned list was page 2 of the unbanned
    # one -- a different list, with no way for the reader to tell.
    next_url = url_for('tag.tags_blocked_list', page=tags.next_num) if tags.has_next else None
    prev_url = url_for('tag.tags_blocked_list', page=tags.prev_num) if tags.has_prev and page != 1 else None

    return render_template('tag/tags_blocked.html', title='Tags blocked on this instance', tags=tags,
                           next_url=next_url, prev_url=prev_url, search=search)


@bp.route('/tag/<tag>/<any(follow, unfollow, feature, unfeature):action>', methods=['POST'])
@login_required
def tag_follow_or_feature(tag, action):
    """R7 on the web: follow a hashtag (its posts join the home feed of a person who asked for them) or feature it on
    one's profile, and undo either (app.shared.featured, as Mastodon's tag endpoints). Only a hashtag PieFed knows
    and has not banned."""
    tag = Tag.query.filter(Tag.name == tag.lower(), Tag.banned.is_(False)).first() or abort(404)
    act = {'follow': featured.follow_tag, 'unfollow': featured.unfollow_tag, 'feature': featured.feature_tag,
           'unfeature': featured.unfeature_tag}[action]
    refused = False
    try:
        act(current_user.id, tag)
    except Exception:   # too_many, the only refusal
        refused = True
    if request.headers.get('HX-Request') and ui.is_modern() and ui.page_is_modern():
        # the modern UI's button, swapped for the new state (spec 2026-12-12-tag-and-server-discovery-design.md)
        kind = action.removeprefix('un')
        return render_template('tag/_follow_button.html', tag_row=tag, tag_kind=kind,
                               tag_on=action == kind and not refused, tag_refused=refused)
    if refused:
        flash(_('You already follow or feature as many hashtags as you may.'), 'warning')
    # back to the page the button was on (the tag page, the side column, the tags directory), if it is ours
    return back(url_for('tag.show_tag', tag=tag.name))


@bp.route('/tag/<tag>/ban', methods=['POST'])
@login_required
@permission_required('manage blocklists')
def tag_ban(tag):
    tag = Tag.query.filter(Tag.name == tag.lower()).first()
    if tag:
        tag.banned = True
        db.session.commit()
        # tag.purge_content()
        # The message says only what the ban does. purge_content() above is
        # commented out, so the posts carrying the tag survive; the flash used
        # to claim they had been deleted, and a moderator who believed it did
        # not go and delete them.
        flash(_('%(name)s banned for all users.', name=tag.name))
        return redirect(url_for('tag.tags'))
    else:
        abort(404)


@bp.route('/tag/<tag>/unban', methods=['POST'])
@login_required
@permission_required('manage blocklists')
def tag_unban(tag):
    tag = Tag.query.filter(Tag.name == tag.lower()).first()
    if tag:
        tag.banned = False
        db.session.commit()
        flash(_('%(name)s un-banned for all users.', name=tag.name))
        return redirect(url_for('tag.show_tag', tag=tag.name))
    else:
        abort(404)


@bp.route('/tags/cloud')
@bp.route('/tags/cloud/<type>/<int:category_id>', methods=['GET'])
@login_required_if_private_instance
def tag_cloud(type=None, category_id=None):
    TAG_CLOUD_MAX_TAGS = 50  # max tags in a community/topic/feed tag cloud
    GLOBAL_TAG_CLOUD_MAX_TAGS = 100  # max tags in the global (all communities) tag cloud
    community = None
    topic = None
    feed = None
    community_ids = []
    global_scope = type is None
    view = request.args.get('view', 'cloud')
    # type=int, as the rest of this module reads it: int() bare was a 500 on a
    # crafted page.
    page = request.args.get('page', 1, type=int)

    if type == 'community':
        community = db.session.get(Community, category_id) or abort(404)
        community_ids.append(community.id)
    elif type == 'topic':
        topic = db.session.get(Topic, category_id) or abort(404)
        # get posts from communities in that topic
        if topic.show_posts_in_children:  # include posts from child topics
            topic_ids = topic_routes.get_all_child_topic_ids(topic)
        else:
            topic_ids = [topic.id]
        # list(), not the ScalarResult itself: it is a one-shot cursor, and this
        # function reads community_ids TWICE -- once for the counting query and
        # again for the co-occurrence subquery. The second read saw an exhausted
        # iterator and rendered an empty IN, so a topic's cloud never drew a
        # single relationship. The community and feed branches build real lists,
        # which is why only the topic branch was affected.
        community_ids = list(db.session.execute(
            text('SELECT id FROM community WHERE banned is false AND topic_id IN :topic_ids'),
            {'topic_ids': tuple(topic_ids)}).scalars())
    elif type == 'feed':
        feed = db.session.get(Feed, category_id) or abort(404)
        # D1394, as show_tag:78. The id is in the path here rather than the
        # query string, which changes nothing about who may send it.
        if not feed_readable_by(feed, current_user.id if current_user.is_authenticated else None):
            abort(404)
        # get the feed_ids
        if feed.show_posts_in_children:  # include posts from child feeds
            feed_ids = feed_routes.get_all_child_feed_ids(feed)
        else:
            feed_ids = [feed.id]

        # for each feed get the community ids (FeedItem) in the feed
        # used for the posts searching
        for fid in feed_ids:
            for item in FeedItem.query.filter_by(feed_id=fid).all():
                community_ids.append(item.community_id)
    elif not global_scope:
        # A category this route does not understand used to fall through the
        # chain and render an empty cloud with a 200, which looks like a real
        # one. The three types it does understand each 404 on a bad id above.
        abort(404)

    # A private community is invite-only, so its tags belong to its members.
    if current_user.is_authenticated:
        readable_communities = or_(Community.private == False,
                                   Community.id.in_(community_membership_private(current_user.id)))
    else:
        readable_communities = Community.private == False

    # the global cloud draws the last month's posts of every community
    in_scope = Post.posted_at >= utcnow() - timedelta(days=30) if global_scope else Post.community_id.in_(community_ids)

    # Get tags with post counts
    # The cloud is a navigation surface, so it must count exactly the posts
    # show_tag will show: a tag whose only posts are hidden leads to an empty
    # page, and a count inflated by them draws the word at the wrong size.
    # Joining Community here rather than filtering in the branches above
    # applies the access control to every scope at once.
    tags_query = db.session.query(Tag, db.func.count(Post.id).label('num_posts')). \
        filter(Tag.banned == False). \
        join(post_tag, post_tag.c.tag_id == Tag.id). \
        join(Post, Post.id == post_tag.c.post_id). \
        join(Community, Community.id == Post.community_id). \
        filter(in_scope, Post.deleted == False,
               Post.status > POST_STATUS_REVIEWING, Post.private == False,
               listable_clause(Post), Community.banned == False). \
        filter(readable_communities)
    tags_query = without_local_only(tags_query, Post).group_by(Tag.id)   # names and counts alike (spec §3.4)
    
    tag_list_results = tags_query.paginate(page=page, per_page=50, error_out=False)
    if global_scope:
        next_url = url_for('tag.tag_cloud', view='list',
                           page=tag_list_results.next_num) if tag_list_results.has_next else None
        prev_url = url_for('tag.tag_cloud', view='list',
                           page=tag_list_results.prev_num) if tag_list_results.has_prev and page != 1 else None
    else:
        next_url = url_for('tag.tag_cloud', type=type, category_id=category_id, view='list',
                           page=tag_list_results.next_num) if tag_list_results.has_next else None
        prev_url = url_for('tag.tag_cloud', type=type, category_id=category_id, view='list',
                           page=tag_list_results.prev_num) if tag_list_results.has_prev and page != 1 else None

    cloud_limit = GLOBAL_TAG_CLOUD_MAX_TAGS if global_scope else TAG_CLOUD_MAX_TAGS
    tag_results = tags_query.order_by(db.desc('num_posts')).limit(cloud_limit).all()

    # Prepare tag data for JavaScript
    tags_data = []
    tag_ids = []
    for tag, num_posts in tag_results:
        tags_data.append({
            'id': tag.id,
            'text': tag.name,
            'numPosts': num_posts
        })
        tag_ids.append(tag.id)

    # Calculate tag relationships (co-occurrence in posts)
    relationships = {}
    if tag_ids:
        # Find all posts with multiple tags and count co-occurrences
        for tag1_id in tag_ids:
            # Find posts that contain this tag
            posts_with_tag1 = db.session.query(post_tag.c.post_id).filter(
                post_tag.c.tag_id == tag1_id
            ).join(Post, Post.id == post_tag.c.post_id). \
                join(Community, Community.id == Post.community_id).filter(
                in_scope,
                Post.deleted == False,
                Post.status > POST_STATUS_REVIEWING,
                Post.private == False,
                listable_clause(Post),
                Community.banned == False,
                readable_communities
            )
            posts_with_tag1 = without_local_only(posts_with_tag1, Post).subquery()
            
            # Find other tags that appear in the same posts
            cooccurrence_counts = db.session.query(
                post_tag.c.tag_id.label('tag2_id'),
                db.func.count().label('count')
            ).filter(
                post_tag.c.post_id.in_(db.select(posts_with_tag1.c.post_id)),
                post_tag.c.tag_id.in_(tag_ids),
                post_tag.c.tag_id != tag1_id
            ).group_by(post_tag.c.tag_id).all()

            if cooccurrence_counts:
                relationships[tag1_id] = {
                    tag2_id: count for tag2_id, count in cooccurrence_counts
                }

    return render_template('tag/tag_cloud.html', title=_('Tags in all communities') if global_scope else f'{type.capitalize()} tags',
                           community=community, topic=topic, feed=feed, tag_list=tag_list_results,
                           next_url=next_url, prev_url=prev_url, tags_data=tags_data, view=view,
                           tag_relationships=relationships, category=type, category_id=category_id)


@bp.route('/tags/posts/<int:tag_id>')
@login_required_if_private_instance
def tag_posts(tag_id):
    posts = Post.query.join(Community, Community.id == Post.community_id). \
        join(post_tag, post_tag.c.post_id == Post.id).filter(post_tag.c.tag_id == tag_id). \
        filter(Community.banned == False, Post.deleted == False, Post.status > POST_STATUS_REVIEWING,
               Post.private == False, listable_clause(Post))
    posts = without_local_only(posts, Post)

    if current_user.is_authenticated:
        # filter domains and instances
        domains_ids = blocked_domains(current_user.id)
        if domains_ids:
            posts = posts.filter(or_(Post.domain_id.not_in(domains_ids), Post.domain_id == None))
        instance_ids = blocked_or_banned_instances(current_user.id)
        if instance_ids:
            posts = posts.filter(or_(Post.instance_id.not_in(instance_ids), Post.instance_id == None))
        community_ids = blocked_communities(current_user.id)
        if community_ids:
            posts = posts.filter(Post.community_id.not_in(community_ids))

        # filter blocked users
        blocked_accounts = blocked_users(current_user.id)
        if blocked_accounts:
            posts = posts.filter(Post.user_id.not_in(blocked_accounts))

        # filter language
        if current_user.read_language_ids:
            posts = posts.filter(Post.language_id.in_(tuple(current_user.read_language_ids)))

        # A private community is invite-only, so its posts belong to its members
        # -- the same filter show_tag applies. Without it this route served them
        # to anyone who knew the tag's id.
        posts = posts.filter(or_(Community.private == False,
                                 Community.id.in_(community_membership_private(current_user.id))))
    else:
        posts = posts.filter(Community.private == False)

    # type=int, as show_tag reads the same idea: a crafted community_id used to
    # reach int() bare and was a 500.
    if community_id := request.args.get('community_id', type=int):
        posts = posts.filter(Post.community_id == community_id)

    # D1395. `type=int`, as `community_id` eleven lines above already reads it,
    # and for the same reason -- which P4 of sub-project 68 named but only half
    # repaired. That round added the `or abort(404)` beside this, which answers
    # the id that names no topic; the id that is not one never got that far.
    # Measured: `?topic_id=abc` reached `db.session.get(Topic, 'abc')` and
    # Postgres answered `InvalidTextRepresentation: invalid input syntax for type
    # integer: "abc"`, a 500 on a page anybody can open. `1.5` and `null` were
    # the same. An id that does not parse names no topic either, so it gets the
    # answer an absent parameter gets.
    if topic_id := request.args.get('topic_id', type=int):
        topic = db.session.get(Topic, topic_id) or abort(404)
        # get posts from communities in that topic
        if topic.show_posts_in_children:  # include posts from child topics
            topic_ids = topic_routes.get_all_child_topic_ids(topic)
        else:
            topic_ids = [topic.id]
        community_ids = db.session.execute(text('SELECT id FROM community WHERE banned is false AND topic_id IN :topic_ids'),
                                           {'topic_ids': tuple(topic_ids)}).scalars()
        posts = posts.filter(Post.community_id.in_(community_ids))

    # D1395, as topic_id above.
    if feed_id := request.args.get('feed_id', type=int):
        feed = db.session.get(Feed, feed_id) or abort(404)
        # D1394, as show_tag:78.
        if not feed_readable_by(feed, current_user.id if current_user.is_authenticated else None):
            abort(404)
        # get the feed_ids
        if feed.show_posts_in_children:  # include posts from child feeds
            feed_ids = feed_routes.get_all_child_feed_ids(feed)
        else:
            feed_ids = [feed.id]

        # for each feed get the community ids (FeedItem) in the feed
        # used for the posts searching
        feed_community_ids = []
        for fid in feed_ids:
            for item in FeedItem.query.filter_by(feed_id=fid).all():
                feed_community_ids.append(item.community_id)
        posts = posts.filter(Post.community_id.in_(feed_community_ids))

    if current_user.is_anonymous or current_user.ignore_bots == 1:
        posts = posts.filter(Post.from_bot == False)
    if current_user.is_authenticated and current_user.ignore_reposters == 1:
        posts = posts.filter(Post.from_reposter == False)
    posts = posts.order_by(desc(Post.posted_at)).limit(70).all()

    return flask.render_template('tag/tag_posts.html', posts=posts)
