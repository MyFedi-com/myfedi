import hmac
import os.path
import json
import time
from datetime import timedelta, timezone
from random import randint
from urllib.parse import urlencode

import flask
from markupsafe import Markup, escape
from sqlalchemy import or_, and_, func, select
from sqlalchemy.orm import joinedload
from ua_parser import parse as uaparse

from app import plugins
from app.extensions import db, cache, limiter
from app import anoobis as anoobis_challenge
from app.cookies import cookie_secure
from app.usage_stats import record_script_run, record_trap_hit, record_verdict
from app.cms import members_only_refusal, public_help_pages
from app.page_meta import cms_page_head
from app.branding import current_branding, onion_url, own_value
from app.activitypub.util import users_total, active_month, local_posts, local_communities, \
    lemmy_site_data, is_activitypub_request, find_microblogging_community
from app.discovery import KIND_COMMUNITY
from app.discovery import MEDIA_SOFTWARE
from app.discovery.media import MEDIA_COMMUNITY_SQL, platform_community_clause
from app.discovery.search import discovery_fallback
from app.activitypub.signature import default_context, LDSignature, HttpSignature
from app.admin.util import topics_for_form
from app.api.alpha.utils.misc import get_resolve_object
from app.community.util import hashtags_recent
from app.constants import COMMUNITY_KIND_MICROBLOGS, MICROBLOGS_COMMUNITY_NAME, SUBSCRIPTION_PENDING, SUBSCRIPTION_MEMBER, SUBSCRIPTION_OWNER, SUBSCRIPTION_MODERATOR, \
    POST_STATUS_REVIEWING, VERSION, POST_FORM_TYPES, POST_TYPE_ARTICLE, SRC_WEB
from app.email import send_email, send_registration_approved_email, mail_name, brand_name, from_header
from app.inoculation import inoculation
from app.community import server_view_list
from app import timeline_live
from app.community.live import HOME_LIVE_FILTERS, LIVE_LIMIT, LIVE_WINDOW, SIDEBAR_LIVE_LIMIT, home_live_available, live_wanted, \
    home_live_key, sidebar_live_filter, sidebar_live_hidden
from app.main import bp
from app.onion import is_onion_request
from flask import g, flash, request, current_app, url_for, redirect, make_response, jsonify, send_file, send_from_directory, abort, session
from flask_login import current_user
from flask_babel import _
from sqlalchemy import desc, text

from app.main.forms import ShareLinkForm, QuickPostForm, QUICK_POST_MAX
from app.community.forms import CreateDiscussionForm
from app.community.util import notify_admins_of_post_needing_approval
import app.shared.post as shared_post
from app.connections.dispatch import offered_connections
from app.main.util import sidebar_active_communities, sidebar_new_instances, sidebar_upcoming_events, \
    sidebar_new_communities, _base_list_communities_context, reload_url
from app.shared.tasks.maintenance import refresh_instance_chooser
from app.translation import LibreTranslateAPI
from app.feed_domains import feed_view_domain, listed_feeds_clause
from app.local_only import hidden_here, hidden_here_sql, shown_here, without_local_only, without_local_only_actors
from app.plain_names import instance_details_shown, plain_communities, plain_list_clause
from app.local_names import local_named, split_local_name
from app.visibility import listable_clause, modlog_domain_clause, modlog_local_only_clause, modlog_open_clause, \
    visible_to_clause
from app.federation_urls import admins_shown_on, domain_site_name, federating_storefront, instance_actor_public_key, instance_actor_url
from app.profile_search import listed_profile_names
from app.feed_levels import FRONT_PAGE, QUIET, has_quiet
from app.reading import home_caught_up
from app.share_target import shared_actor
from app.storefront import current_instance_id, current_storefront, primary_domain, domain_authority, \
    domain_base_url, hidden_instance_ids, hosted_instance_ids, local_feed_instance_ids, local_feed_instances_sql, \
    local_feed_sql, on_domain, serves_site_pages, site_page_base, storefront_host, storefront_cache_key, storefront_link, \
    storefront_url
from app.utils import can_create_post, validation_required, approval_required, show_ban_message, user_ip_banned, quoted_etag
from app.utils import render_template, ensure_rss_token, get_setting, request_etag_matches, return_304, blocked_domains, \
    site_last_active, \
    ap_datetime, shorten_string, user_filters_home, \
    joined_communities, joined_server_views, moderating_communities, markdown_to_html, \
    blocked_or_banned_instances, communities_banned_from, topic_tree, recently_upvoted_posts, recently_downvoted_posts, \
    menu_topics, blocked_communities, \
    permission_required, debug_mode_only, ip_address, menu_instance_feeds, menu_my_feeds, menu_subscribed_feeds, \
    feed_tree_public, gibberish, get_deduped_post_ids, paginate_post_ids, post_ids_to_models, html_to_text, \
    get_redis_connection, subscribed_feeds, joined_or_modding_communities, login_required_here, login_required_if_private_instance, \
    retrieve_image_hash, possible_communities, post_destination_sections, remove_tracking_from_link, reported_posts, \
    moderating_communities_ids, user_notes, login_required, safe_order_by, filtered_out_communities, \
    num_topics, referrer, block_honey_pot, user_pronouns, get_instance_stickies, \
    community_membership_private, favorite_communities, mimetype_from_url, check_anoobis, get_request, \
    store_files_in_s3, calculate_rss_cache_timeout, is_safe_redirect_target, feed_readable_by, refuse_if_private_instance, feed_entry_body, as_rss_reader
from app.models import Community, CommunityMember, Post, Site, User, utcnow, Topic, Instance, \
    Notification, Language, community_language, ModLog, Feed, FeedItem, CmsPage, BannedInstances, BotChallenge
from app.ldap_utils import test_ldap_connection, sync_user_to_ldap, login_with_ldap
from app.rss_extras import RSSFeed
import boto3
from bs4 import BeautifulSoup
from app.activitypub.routes import replay_inbox_request, paged_outbox, AP_CACHE_COLLECTION, ap_media_type
import app.extensions as app_pkg
from app.form_choices import select_choices


from app.admin.scope import domain_choices as picker_domains
from app.permissions import domains_for, here, user_access
from app.main.util import community_adding_rights
@bp.route('/', methods=['HEAD', 'GET'])
@bp.route('/home', methods=['GET'])
@bp.route('/home/<sort>', methods=['GET'])
@bp.route('/home/<sort>/<view_filter>', methods=['GET'])
@login_required_if_private_instance
def index(sort=None, view_filter=None):
    if is_activitypub_request():
        return activitypub_application()

    if sort is None:
        sort = current_user.default_sort if current_user.is_authenticated else 'hot'

    if view_filter is None:
        view_filter = current_user.default_filter if current_user.is_authenticated else g.site.default_filter
        # anonymous users cannot use "subscribed"
        if current_user.is_anonymous and view_filter == 'subscribed':
            view_filter = 'popular'
        if view_filter is None:
            view_filter = 'subscribed' if current_user.is_authenticated else 'popular'

    page = request.args.get('page', 0, type=int)
    tag = request.args.get('tag', '')
    live = sort == 'live' and home_live_available(current_user, view_filter, page, tag)
    if sort == 'live' and not live:
        sort = 'new'

    # If nothing has changed since their last visit, return HTTP 304
    current_etag = f"{sort}_{view_filter}_{storefront_host()}_{site_last_active()}"
    if current_user.is_anonymous and request_etag_matches(current_etag):
        return return_304(current_etag)

    verification_warning()
    block_honey_pot()

    return home_page(sort, view_filter,
                     page=page,
                     result_id=request.args.get('result_id', gibberish(15)) if current_user.is_authenticated else None,
                     low_bandwidth=request.cookies.get('low_bandwidth', '0') == '1',
                     tag=tag, live=live)


@bp.route('/home/live_posts/<view_filter>', methods=['GET'])
@login_required
@limiter.limit('12/minute', key_func=lambda: f'live:{current_user.id}:{request.view_args["view_filter"]}')
def home_live_posts(view_filter):
    """New teasers for a home tab's Live view, filtered for the viewer exactly as the tab is.
    204 when nothing is new; the client advances its cursor from X-Live-Cursor."""
    if view_filter not in HOME_LIVE_FILTERS:
        abort(404)
    if view_filter == 'subscribed' and timeline_live.asked('following'):   # Microblog mode's Following: its own posts
        return timeline_live.following_fragment()                          # and replies, and its own cursor
    after = request.args.get('after', type=int)
    if after is None:
        abort(400)

    community_ids, community_sql = home_feed_source(view_filter)
    post_ids = get_deduped_post_ids('', community_ids, 'new', include_following=view_filter == 'subscribed',
                                    community_sql=community_sql, include_galleries=view_filter == 'media',
                                    newer_than=(after, utcnow() - LIVE_WINDOW))[:LIVE_LIMIT]
    if not post_ids:
        return '', 204

    user_id = current_user.get_id()
    response = make_response(render_template(
        'community/_live_posts.html', posts=post_ids_to_models(post_ids, 'new'), sort='new',
        show_post_community=True, low_bandwidth=request.cookies.get('low_bandwidth', '0') == '1',
        content_filters=user_filters_home(current_user.id),
        recently_upvoted=recently_upvoted_posts(current_user.id),
        recently_downvoted=recently_downvoted_posts(current_user.id),
        communities_banned_from_list=communities_banned_from(current_user.id),
        reported_posts=reported_posts(user_id), user_notes=user_notes(user_id),
        joined_communities=joined_or_modding_communities(user_id),
        moderated_community_ids=moderating_communities_ids(user_id), user_pronouns=user_pronouns()))
    response.headers['X-Live-Cursor'] = str(max(post_ids))
    return response


@bp.route('/sidebar/live_posts', methods=['GET'])
@login_required
@limiter.limit('12/minute', key_func=lambda: f'live:{current_user.id}:sidebar')
def sidebar_live_posts():
    """New posts for the sidebar's live feed box: the home page's All tab with every microblog added, or its
    Subscribed tab when the viewer chose followed people and communities, filtered as that tab is, as a list of titles (spec
    2026-11-22-sidebar-live-feed). 204 when nothing is new; the client advances its cursor from X-Live-Cursor."""
    after = request.args.get('after', type=int)
    if after is None:
        abort(400)
    view_filter = sidebar_live_filter(current_user)
    community_ids, community_sql = home_feed_source(view_filter)
    # All posts takes in every microblog too, which the All tab leaves out (spec amendment A)
    post_ids = get_deduped_post_ids('', community_ids, 'new', include_following=view_filter == 'subscribed',
                                    community_sql=community_sql, include_microblogs=view_filter == 'all',
                                    newer_than=(after, utcnow() - LIVE_WINDOW))[:SIDEBAR_LIVE_LIMIT]
    if not post_ids:
        return '', 204
    content_filters = user_filters_home(current_user.id)
    posts = [post for post in post_ids_to_models(post_ids, 'new')
             if not sidebar_live_hidden(post, current_user, content_filters)]
    response = make_response(render_template('_sidebar_live_posts.html', posts=posts))
    response.headers['X-Live-Cursor'] = str(max(post_ids))   # past the ones left out too
    return response


def home_feed_source(view_filter: str):
    """The communities a home tab draws from, for the current viewer, as get_deduped_post_ids
    takes them: (community_ids, community_sql). Shared by the home page and its Live fragment."""
    # view filter - subscribed/local/all
    community_ids = [-1]
    low_quality_filter = 'AND c.low_quality is false' if current_user.is_authenticated and current_user.hide_low_quality else ''
    if current_user.is_authenticated:
        modded_communities = moderating_communities_ids(current_user.id)
        pc = community_membership_private(current_user.id)
        if len(pc) == 0:    # tuples must have at least 2 elements, I think?
            private_communities = tuple([0, 0])
        else:
            private_communities = tuple(pc + [0])
    else:
        modded_communities = []
        private_communities = ()
    if len(private_communities) == 0:
        private_communities = tuple([0, 0])

    community_sql = None
    if view_filter in ('subscribed', 'quiet') and current_user.is_authenticated:
        # Joined draws from the member's Front page communities, Quiet from their Quiet ones (calm reading §4)
        community_ids = db.session.execute(text(
            'SELECT id FROM community as c INNER JOIN community_member as cm ON cm.community_id = c.id WHERE cm.is_banned is false AND cm.user_id = :user_id AND cm.feed_level = :level'),
                                           {'user_id': current_user.id,
                                            'level': FRONT_PAGE if view_filter == 'subscribed' else QUIET}).scalars()
    elif view_filter == 'local':
        # Local is the local feed domains' own communities (this domain's, or every domain's when it says so): the
        # local test (their instance rows) and the domain test both hold, because a legacy community on the primary row
        # may be stamped with another domain's site_domain_id
        on_these_domains = f'{local_feed_instances_sql()} AND {local_feed_sql()}'
        # every domain's microblogs community, not only the primary's (spec 2026-12-09-per-domain-microblogs-design.md)
        not_microblogs = f"c.kind != '{COMMUNITY_KIND_MICROBLOGS}'"
        if current_user.is_anonymous:
            community_sql = f'c.private is false and {on_these_domains} and {not_microblogs} {low_quality_filter}'
        else:
            community_sql = f'(c.private is false OR c.id IN {private_communities}) and {not_microblogs} AND {on_these_domains} {low_quality_filter}'
        community_ids = [0]
    elif view_filter == 'popular':
        if current_user.is_anonymous:
            community_sql = 'c.show_popular is true and c.private is false AND c.low_quality is false'
        else:
            community_sql = f'(c.private is false OR c.id IN {private_communities}) AND c.show_popular is true {low_quality_filter}'
        community_ids = [0]
    elif view_filter == 'media':   # D24: PeerTube and Castopod only, a subset of All
        if current_user.is_anonymous:
            community_sql = f'{MEDIA_COMMUNITY_SQL} AND c.show_all is true AND c.private is false AND c.low_quality is false'
        else:
            community_sql = f'(c.private is false OR c.id IN {private_communities}) AND c.show_all is true AND {MEDIA_COMMUNITY_SQL} {low_quality_filter}'
        community_ids = [0]
    elif view_filter == 'all' or current_user.is_anonymous:
        community_ids = [-1]  # Special value to indicate 'All'
    elif view_filter == 'moderating':
        community_ids = modded_communities

    community_ids = list(community_ids)
    return community_ids, community_sql


def home_canonical(page: int, tag: str) -> str:
    """The home page's URL for its canonical link, on the default domain (site_page_base): `/home` is `/`, and of the
    query string only what changes the listing (`page`, `tag`) is kept, so stray parameters are not seen as more
    pages."""
    path = '/' if request.path in ('/', '/home') else request.path
    query = urlencode([(name, value) for name, value in (('page', page), ('tag', tag)) if value])
    return site_page_base() + path + (f'?{query}' if query else '')


def site_json_ld(branding) -> dict:
    """schema.org data naming this domain's site and its operator, for the home and About pages: what a search engine
    otherwise guesses from the page's prose. Only what the domain's branding states; each domain names itself."""
    base = storefront_url()
    organization = {'@type': 'Organization', '@id': f'{base}/#organization', 'name': branding.name, 'url': f'{base}/'}
    if branding.logo:
        organization['logo'] = branding.logo if branding.logo.startswith(('https://', 'http://')) else base + branding.logo
    website = {'@type': 'WebSite', '@id': f'{base}/#website', 'name': branding.name, 'url': f'{base}/',
               'publisher': {'@id': f'{base}/#organization'}}
    if branding.description:
        website['description'] = html_to_text(branding.description)
    return {'@context': 'https://schema.org', '@graph': [organization, website]}


def first_paragraph_text(html: str | None) -> str:
    """The text of `html`'s first paragraph, else of all of it: a search description is one thought, and the whole text
    cut at 150 characters ran from the opening sentence into the next heading ("...the fediverse.\nWhat you ge...")."""
    paragraph = BeautifulSoup(html or '', 'html.parser').find('p')
    text = paragraph.get_text() if paragraph is not None else html_to_text(html or '')
    return ' '.join(text.split())


def site_description(branding) -> str:
    """A domain's summary for search results and link previews: its About text's first paragraph, else its sidebar."""
    return shorten_string(first_paragraph_text(branding.about_html) or html_to_text(branding.sidebar), 150)


def home_page(sort, view_filter, page, result_id, low_bandwidth, tag, live=False):

    current_etag = f"{sort}_{view_filter}_{storefront_host()}_{site_last_active()}"
    page_length = 20 if low_bandwidth else current_app.config['PAGE_LENGTH']

    if current_user.is_authenticated and current_user.page_length and current_user.page_length < page_length:
        page_length = current_user.page_length

    if current_user.is_authenticated:
        ensure_rss_token(current_user)  # so a private rss feed can be generated
        modded_communities = moderating_communities_ids(current_user.id)
    else:
        modded_communities = []
    enable_mod_filter = len(modded_communities) > 0
    community_ids, community_sql = home_feed_source(view_filter)

    query_sort = 'new' if live else sort  # Live is the New order, kept current by live_feed.js
    post_ids = get_deduped_post_ids('' if live else result_id, community_ids, query_sort, tag,
                                    include_following=view_filter == 'subscribed' and current_user.is_authenticated,
                                    community_sql=community_sql, include_galleries=view_filter == 'media')
    has_next_page = len(post_ids) > (page + 1) * page_length  # page is 0-based; `page + 1 * page_length` was page + page_length (D781)
    post_ids = paginate_post_ids(post_ids, page, page_length=page_length)
    posts = post_ids_to_models(post_ids, query_sort)
    live_cursor = max(post_ids, default=0) if live else 0

    if page == 0 and not live:
        # First page of the home feed, include any instance-wide stickies if they are present and visible
        instance_stickies = get_instance_stickies(community_ids=community_ids, sort=sort)
    else:
        instance_stickies = []

    if current_user.is_anonymous:
        content_filters = {'-1': {'trump', 'elon', 'musk'}}
    else:
        content_filters = user_filters_home(current_user.id)

    # Pagination
    if live:  # older posts continue in the plain New list
        next_url = url_for('main.index', page=page + 1, sort='new', view_filter=view_filter) if has_next_page else None
    else:
        next_url = url_for('main.index', page=page + 1, sort=sort, view_filter=view_filter,
                           result_id=result_id) if has_next_page else None
    prev_url = url_for('main.index', page=page - 1, sort=sort, view_filter=view_filter,
                       result_id=result_id) if page > 0 else None

    # Sidebar
    active_communities = shown_here(sidebar_active_communities(current_user.get_id()))   # cached for every domain
    new_communities = shown_here(sidebar_new_communities(current_user.get_id()))
    instances = sidebar_new_instances()
    upcoming_events = sidebar_upcoming_events(hidden_here_sql('p', Post))

    # Voting history and ban status
    if current_user.is_authenticated:
        recently_upvoted = recently_upvoted_posts(current_user.id)
        recently_downvoted = recently_downvoted_posts(current_user.id)
        communities_banned_from_list = communities_banned_from(current_user.id)
    else:
        recently_upvoted = []
        recently_downvoted = []
        communities_banned_from_list = []

    user_id = current_user.get_id()

    rss_token = f'?token={current_user.rss_token}' if current_user.is_authenticated else ''

    if current_user.is_anonymous:
        rss_feed = [
            (_('Local posts'), 'index/feed/local'),
        ]
    else:
        rss_feed = [
            (_('Posts from joined communities'), f'index/feed/subscribed{rss_token}'),
            (_('Local posts'), f'index/feed/local{rss_token}'),
            (_('Posts from popular communities'), f'index/feed/popular{rss_token}'),
            (_('All posts'), f'index/feed/all{rss_token}'),
        ]

    if request.args.get('fragment'):
        caught_up = seen_at = None   # the page marks where new ends; a refresh of its list moves nothing
    else:
        caught_up, seen_at = home_caught_up(posts, sort, view_filter, page, live)

    if request.args.get('fragment'):
        resp = make_response(render_template('index_fragment.html', posts=posts,
                                             show_post_community=True, low_bandwidth=low_bandwidth,
                                             recently_upvoted=recently_upvoted,
                                             recently_downvoted=recently_downvoted,
                                             communities_banned_from_list=communities_banned_from_list,
                                             SUBSCRIPTION_PENDING=SUBSCRIPTION_PENDING,
                                             SUBSCRIPTION_MEMBER=SUBSCRIPTION_MEMBER,
                                             etag=current_etag,
                                             instance_stickies=instance_stickies,
                                             content_filters=content_filters, sort=sort, view_filter=view_filter,
                                             reported_posts=reported_posts(user_id),
                                             user_notes=user_notes(user_id),
                                             joined_communities=joined_or_modding_communities(user_id),
                                             moderated_community_ids=moderating_communities_ids(user_id),
                                             enable_mod_filter=enable_mod_filter,
                                             has_topics=num_topics() > 0, time=time,
                                             user_pronouns=user_pronouns(),
                                             ))
    else:
        branding = current_branding()
        resp = make_response(render_template('index.html', posts=posts, active_communities=active_communities,
                               new_communities=new_communities, upcoming_events=upcoming_events,
                               show_post_community=True, low_bandwidth=low_bandwidth, recently_upvoted=recently_upvoted,
                               recently_downvoted=recently_downvoted, new_instances=instances,
                               communities_banned_from_list=communities_banned_from_list,
                               SUBSCRIPTION_PENDING=SUBSCRIPTION_PENDING, SUBSCRIPTION_MEMBER=SUBSCRIPTION_MEMBER,
                               etag=current_etag, next_url=next_url,
                               prev_url=prev_url, instance_stickies=instance_stickies,
                               title=f"{branding.name} - {branding.description}",
                               description=site_description(branding),
                               canonical=home_canonical(page, tag), json_ld=site_json_ld(branding),
                               content_filters=content_filters, sort=sort, view_filter=view_filter,
                               announcement=get_setting('announcement_html', get_setting('announcement')),
                               reported_posts=reported_posts(user_id),
                               user_notes=user_notes(user_id),
                               joined_communities=joined_or_modding_communities(user_id),
                               moderated_community_ids=moderating_communities_ids(user_id),
                               inoculation=inoculation[randint(0, len(inoculation) - 1)] if g.site.show_inoculation_block else None,
                               enable_mod_filter=enable_mod_filter,
                               has_topics=num_topics() > 0, time=time,
                               user_pronouns=user_pronouns(),
                               rss_feed=rss_feed, live=live,
                               live_cursor=live_cursor, live_filters=HOME_LIVE_FILTERS if live_wanted(current_user) else (),
                               live_key=home_live_key(view_filter) if live else '',
                               reload_url='' if live else reload_url(sort, view_filter),
                               tags=hashtags_recent(content_filters),
                               caught_up=caught_up, seen_at=seen_at,
                               has_quiet=current_user.is_authenticated and has_quiet(current_user.id),
                               ))
    if current_user.is_anonymous:
        resp.headers.set('ETag', quoted_etag(current_etag))
        resp.headers.set('Vary', 'Accept, Accept-Language')
        resp.headers.set('Cache-Control', 'public, max-age=60')
    else:
        resp.headers.set('Vary', 'Accept, Cookie, Accept-Language')
        resp.headers.set('Cache-Control', 'private, max-age=15, must-revalidate')

    return resp


@bp.route('/topics', methods=['GET'])
@login_required_if_private_instance
def list_topics():
    verification_warning()
    topics = topic_tree()

    return render_template('list_topics.html', topics=topics, title=_('Browse by topic'),
                           low_bandwidth=request.cookies.get('low_bandwidth', '0') == '1')


@bp.route('/add_post', methods=['GET'])
@login_required
def add_post():
    """The "Create post" button outside a community: the user picks where to post from the main menu's list of
    communities (favorites, moderating, joined), finds another, or creates one.

    A compose form's post types come from its community (Poll and Event are dead for a Lemmy one, Audio shows only
    for a podcast), so the form must open on the community the user chose, not one picked for them. No community is
    preselected (owner ruling 2026-10-17). `?community=<id>` goes on to that community's form, keeping `&type=` --
    the compose form's community select comes back through here when it changes.
    """
    poss_communities = possible_communities(plain=False)   # every one: the picker's list is grouped differently
    chosen = request.args.get('community', '')
    if chosen.isascii() and chosen.isdigit():
        allowed = {community_id for section in poss_communities.values() for community_id, _name in section}
        community = db.session.get(Community, int(chosen)) if int(chosen) in allowed else None
        if community is not None:
            kind = request.args.get('type')
            return redirect(url_for('community.add_post', actor=community.link(),
                                    type=kind if kind in POST_FORM_TYPES else None))
    return choose_community_page(QuickPostForm())


def quick_post_community():
    """The user's home domain's microblogs community when the user may post in it, else None: the chooser's quick
    post box."""
    microblogs = find_microblogging_community(current_user.home_domain())
    return microblogs if can_create_post(current_user, microblogs) else None


def choose_community_page(quick_form):
    """The chooser: a quick post box for the local microblogs community above the list of other communities, which
    leaves microblogs out because the box (and its link to the full compose form) stands for it."""
    microblogs = quick_post_community()
    sections = post_destination_sections()
    if microblogs is not None:
        sections = [(key, label, [picked for picked in communities if picked.id != microblogs.id])
                    for key, label, communities in sections]
    can_create = user_access('create local communities', current_user.get_id(), on=here()) or \
        not g.site.community_creation_admin_only
    return render_template('choose_community.html', title=_('Create post'), sections=sections,
                           can_create=can_create, microblogs=microblogs, quick_form=quick_form,
                           quick_post_max=QUICK_POST_MAX)


@bp.route('/add_post/quick', methods=['POST'])
@login_required
@validation_required
@approval_required
def add_quick_post():
    """The chooser's quick post box: a short post in the local microblogs community, no title or options, so it is a
    microblog post as a Mastodon one is (shared.post.edit_post gives it its title). The full compose form
    (`/c/microblogs/submit`) has the rest."""
    if current_user.banned or user_ip_banned():
        return show_ban_message()
    microblogs = quick_post_community()
    if microblogs is None:
        abort(403)
    quick_form = QuickPostForm()
    if not quick_form.validate_on_submit():
        return choose_community_page(quick_form)
    body = quick_form.body.data.strip()
    # connected accounts (C3): the box has no ticks of its own, so the post goes where the full compose form would
    # have ticked for it (a microblog post always to Bluesky, ATProto spec A5)
    ticked = [connection.id for connection, service in offered_connections(current_user, POST_TYPE_ARTICLE)
              if service.ticked(connection, microblogs)]
    form = CreateDiscussionForm(formdata=None, meta={'csrf': False},
                                data={'communities': microblogs.id, 'title': '', 'body': body, 'notify_author': True,
                                      'language_id': current_user.language_id or g.site.language_id,
                                      'timezone': current_user.timezone, 'visibility': 'public',
                                      'crosspost_to': ticked})
    del form.flair
    try:
        # as community.add_post and the API: plugins may rewrite the title and content (a content filter, say), but
        # not who is posting, where, or what type of post
        post_data = plugins.fire_hook('before_post_create', {
            'title': form.title.data, 'content': form.body.data, 'community': microblogs.name,
            'community_id': microblogs.id, 'post_type': POST_TYPE_ARTICLE, 'user_id': current_user.id})
        form.title.data = post_data.get('title', form.title.data)
        form.body.data = post_data.get('content', form.body.data)
        post = shared_post.make_post(form, microblogs, POST_TYPE_ARTICLE, SRC_WEB)
    except Exception:
        # as community.add_post: logged, not flashed, since the text can name internals
        current_app.logger.exception('quick post failed for user %s', current_user.id)
        flash(_('Your post was not accepted. Please check the server log for details.'), 'error')
        return choose_community_page(quick_form)
    if post.status == POST_STATUS_REVIEWING:
        flash(_('Because your account has not posted before we will review your post before allowing it to be published. Please wait.'), 'warning')
        notify_admins_of_post_needing_approval(post)
    flash(Markup(_('Your post has been created. <a href="/post/%(post_id)d/edit">Edit it</a> if you notice any typos!', post_id=post.id)))
    return redirect(post.slug)


@bp.route('/communities', methods=['GET'])
@limiter.limit("20 per 1 minutes", methods=['GET', 'POST'])
@login_required_if_private_instance
def list_communities():
    verification_warning()
    search_param = request.args.get('search', '').strip()
    home_select = request.args.get('home_select', 'any')
    subscribe_select = request.args.get('subscribe_select', 'any')
    # D1311. `int(request.args.get('topic_id', 0))` is a 500 for anything that
    # is not a number, and one of those is the empty string a select sends when
    # nothing is chosen -- so `/communities?topic_id=` crashed a page anybody
    # can reach. `type=int` answers the default instead of raising.
    topic_id = request.args.get('topic_id', 0, type=int)
    feed_id = request.args.get('feed_id', 0, type=int)
    language_id = request.args.get('language_id', 0, type=int)
    nsfw = request.args.get('nsfw', 'all')
    page = request.args.get('page', 1, type=int)
    instance = request.args.get('instance', '')
    platform = request.args.get('platform', '')
    if platform not in MEDIA_SOFTWARE:   # D24: anything else filters nothing
        platform = ''
    faves = request.args.get('faves', '')   # favourite communities. Using a cute name to avoid name conflict with the favourite_communities function.
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'
    sort_by = request.args.get('sort_by', 'post_reply_count desc')

    if not g.site.enable_nsfw:
        nsfw = 'no'
        hide_nsfw = True
    else:
        hide_nsfw = False

    if request.args.get('prompt'):
        flash(_('You did not choose any topics. Would you like to choose individual communities instead?'))

    topics = topics_for_form(0)
    languages = Language.query.order_by(Language.name).all()
    communities = Community.query.filter_by(banned=False)

    # filter private communities: show only to members
    if current_user.is_authenticated:
        # for authenticated users, show non-private communities OR private communities where they are members
        # `.subquery()` inside `in_()` is an SAWarning ("Coercing Subquery
        # object into a select()") on every request that reaches this line;
        # `.scalar_subquery()` is what SQLAlchemy 2 wants for a one-column
        # subquery and emits the same SQL.
        member_check = db.session.query(CommunityMember.community_id).filter(
            CommunityMember.user_id == current_user.id,
            CommunityMember.is_banned == False
        ).scalar_subquery()
        communities = communities.filter(
            or_(
                Community.private == False,
                Community.id.in_(member_check)
            )
        )
    else:
        # For anonymous users, only show non-private communities
        communities = communities.filter_by(private=False)
    # no local-only one to an anonymous user (owner ruling 2026-10-21), nor one off its own domain (follow-up F6)
    communities = without_local_only_actors(communities, Community)

    if search_param == '':
        pass
    else:
        pattern = server_view_list.like_pattern(search_param)   # %, _ and \ match literally
        communities = communities.filter(or_(Community.title.ilike(pattern, escape='\\'),
                                             Community.ap_id.ilike(pattern, escape='\\')))

    if topic_id > 0:
        communities = communities.filter_by(topic_id=topic_id)
    elif topic_id < 0:
        communities = communities.filter_by(topic_id=None)

    if language_id != 0:
        communities = communities.join(community_language).filter(community_language.c.language_id == language_id)

    if home_select == "local":
        communities = communities.filter(Community.ap_id == None, on_domain(current_storefront(), Community))
    elif home_select == "remote":
        communities = communities.filter(Community.ap_id != None)

    if subscribe_select != "any":
        # get the user's joined communities
        user_joined_communities = joined_communities(current_user.get_id())
        user_moderating_communities = moderating_communities(current_user.get_id())
        # get the joined community ids list
        joined_ids = []
        for jc in user_joined_communities:
            joined_ids.append(jc.id)
        for mc in user_moderating_communities:
            joined_ids.append(mc.id)

        if subscribe_select == "subscribed":
            # filter down to just the joined communities
            communities = communities.filter(Community.id.in_(joined_ids))
        elif subscribe_select == "not_subscribed":
            # filter out the joined communities from all communities
            communities = communities.filter(Community.id.not_in(joined_ids))

    # default to no public feeds
    server_has_feeds = False
    # find all the feeds marked as public
    public_feeds = Feed.query.filter_by(public=True).filter(listed_feeds_clause(feed_view_domain())).order_by(
        Feed.title).all()
    if len(public_feeds) > 0:
        server_has_feeds = True

    create_admin_only = g.site.community_creation_admin_only

    # if filtering by public feed
    # get all the ids of the communities
    # then filter the communites to ones whose ids match the feed
    if feed_id != 0:
        # D1394. Nothing here asked whether the caller may see this feed. The
        # dropdown the parameter comes from offers public feeds only, but the
        # parameter is a query string: `/communities?feed_id=<a private feed>`
        # answered 200 with exactly the communities inside it, to anybody,
        # while `/f/<that feed's name>` redirected the same visitor away with
        # 'Could not find that feed or it is not public'.
        #
        # A feed the caller may not read is treated as one that names nothing,
        # which is the answer this route already gives for an id that names
        # nothing -- an empty list rather than a 404, so an unreadable feed and
        # an absent one cannot be told apart.
        feed_community_ids = []
        if feed_readable_by(db.session.get(Feed, feed_id), current_user.id if current_user.is_authenticated else None):
            for item in FeedItem.query.filter_by(feed_id=feed_id).all():
                feed_community_ids.append(item.community_id)
        communities = communities.filter(Community.id.in_(feed_community_ids))

    # if filtering by home instance
    if instance:
        communities = communities.filter(Community.ap_domain == instance)
    if platform:
        communities = communities.filter(platform_community_clause(platform))

    # D1418. `hide_nsfw = False` stood here, throwing away the decision made at the top of
    # this function: an instance with `enable_nsfw` off sets it True, and this line put it
    # straight back to False. The template shows the NSFW All/Yes/No selector when
    # `hide_nsfw` is falsy, so a site that has disabled NSFW still offered the control.
    # Picking `Yes` on it did nothing -- `nsfw` is already forced to 'no' above -- so the
    # visible effect was an inert filter, not communities that should have been hidden.
    # Both branches above assign the name, so nothing here is left unbound.

    if current_user.is_authenticated:
        if current_user.hide_low_quality:
            communities = communities.filter(Community.low_quality == False)
        banned_from = communities_banned_from(current_user.id)
        if banned_from:
            communities = communities.filter(Community.id.not_in(banned_from))
        if current_user.hide_nsfw == 1:
            nsfw = 'no'
            hide_nsfw = True
            communities = communities.filter(Community.nsfw == False)
        else:
            if nsfw == 'no':
                communities = communities.filter(Community.nsfw == False)
            elif nsfw == 'yes':
                communities = communities.filter(Community.nsfw == True)
        if current_user.hide_nsfl == 1:
            communities = communities.filter(Community.nsfl == False)
        if blocked_community_ids := blocked_communities(current_user.id):
            communities = communities.filter(Community.id.not_in(blocked_community_ids))
        instance_ids = blocked_or_banned_instances(current_user.id)
        if instance_ids:
            communities = communities.filter(or_(Community.instance_id.not_in(instance_ids), Community.instance_id == None))
        filtered_out_community_ids = filtered_out_communities(current_user)
        if len(filtered_out_community_ids):
            communities = communities.filter(Community.id.not_in(filtered_out_community_ids))
        if faves:
            communities = communities.filter(Community.id.in_(favorite_communities(current_user.id)))

    else:
        communities = communities.filter(Community.nsfl == False)
        if nsfw == 'no':
            communities = communities.filter(and_(Community.nsfw == False))
        elif nsfw == 'yes':
            communities = communities.filter(and_(Community.nsfw == True))

    # Without instance details each name is listed once (spec 2026-11-19, plain community names), in the database
    if (plain := plain_list_clause(communities)) is not None:
        communities = communities.filter(plain)

    # dict used for pagination query parameters
    args_dict = dict()
    args_dict["search"] = search_param
    args_dict["home_select"] = home_select
    args_dict["subscribe_select"] = subscribe_select
    args_dict["topic_id"] = topic_id
    args_dict["feed_id"] = feed_id
    args_dict["language_id"] = language_id
    args_dict["nsfw"] = nsfw
    args_dict["instance"] = instance
    args_dict["platform"] = platform

    # Server views (/c/microblogs@<host>) join the list as rows (spec 2026-10-08, server views in the list)
    microblogs = None
    view_rows = None
    # Every server view reads "microblogs" without instance details, so they are listed only with them (plain
    # community names): the microblogs community stands for them. Instance details are a signed-in viewer's setting.
    if instance_details_shown() and server_view_list.view_side_allowed(
            home_select=home_select, subscribe_select=subscribe_select, topic_id=topic_id, language_id=language_id,
            feed_id=feed_id, platform=platform, nsfw=nsfw):
        microblogs = find_microblogging_community()
        blocked = blocked_or_banned_instances(current_user.id)
        keywords = [keyword.strip() for keyword in (current_user.community_keyword_filter or '').split(',')]
        hidden_communities = set(blocked_community_ids) | set(banned_from) | set(filtered_out_community_ids)
        if microblogs.id not in hidden_communities:
            view_rows = server_view_list.server_view_select(
                microblogs.id, search_param, instance, blocked, keywords,
                joined_server_views(current_user.get_id()) if subscribe_select != 'any' else None,
                joined=subscribe_select == 'subscribed')
        else:
            microblogs = None
    communities = server_view_list.paginate_union(
        communities, view_rows, sort_by, page,
        100 if current_user.is_authenticated and not low_bandwidth else 50, microblogs)
    # Interop D24: below the local results, offer what the discovery directory knows and this server does not
    discovered = discovery_fallback(KIND_COMMUNITY, search_param, allow_nsfw=nsfw != 'no',
                                    viewer_id=current_user.id if current_user.is_authenticated else None) \
        if search_param and page == 1 else []
    context = _base_list_communities_context()
    context["next_url"] = url_for('main.list_communities', page=communities.next_num, sort_by=sort_by,
                       **args_dict) if communities.has_next else None
    context["prev_url"] = url_for('main.list_communities', page=communities.prev_num, sort_by=sort_by,
                       **args_dict) if communities.has_prev and page != 1 else None

    context.update({
        "communities": communities,
        "search": search_param,
        "title": _('Communities'),
        "intance": instance,
        "platform": platform,
        "home_select": home_select,
        "topics": topics,
        "languages": languages,
        "topic_id": topic_id,
        "language_id": language_id,
        "sort_by": sort_by,
        "nsfw": nsfw,
        "subscribe_select": subscribe_select,
        "low_bandwidth": low_bandwidth,
        "feed_id": feed_id,
        "server_has_feeds": server_has_feeds,
        "public_feeds": public_feeds,
        "hide_nsfw": hide_nsfw,
        "create_admin_only": create_admin_only,
        "discovered": discovered,
        "faves": faves,
        # One page per page of the listing for search engines, whatever its filters and sort (as topics do).
        "canonical": site_page_base() + url_for('main.list_communities', page=page if page > 1 else None),
    })

    return render_template('list_communities.html', **context)


def modlog_user(name: str):
    """The account a modlog filter names: a local name on its domain (a bare name is the storefront's), else the
    remote account whose handle it is."""
    split = split_local_name(name)
    user = User.query.filter(local_named(User, *split)).first() if split is not None else None
    return user or User.query.filter_by(ap_id=name.lower()).first()


def modlog_shown_name(name: str) -> str:
    """The filter as the page shows it back: on the primary storefront, a handle on SERVER_NAME is its bare name,
    which names the same account there."""
    if current_storefront().is_primary and f"@{current_app.config['SERVER_NAME']}" in name:
        return name.split('@')[0]
    return name


@bp.route('/modlog', methods=['GET'])
@limiter.limit("20 per 1 minutes", methods=['GET', 'POST'])
# A private instance shows nothing to a caller without an account, and this
# page was the exception: it answered 200 with its public entries -- community
# names, actions and reasons -- where /communities and / redirect to the login.
# The `public == True` filter below still governs what a signed-in
# non-moderator sees on a public instance.
@login_required_if_private_instance
@check_anoobis
def modlog():
    page = request.args.get('page', 1, type=int)
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'
    mod_action = request.args.get('mod_action', '')
    suspect_user_name = request.args.get('suspect_user_name', '')
    # D1395, and D1389's shape verbatim: `int()` behind a `!= ''` test, which
    # only rules out the empty string. `?communities=abc` was
    # `ValueError: invalid literal for int() with base 10: 'abc'` and a 500 on a
    # page anybody can open -- the modlog is public. `type=int` answers the
    # default instead of raising, as :313 records for this same file.
    community_id = request.args.get('communities', 0, type=int)
    user_name = request.args.get('user_name', '')
    can_see_names = False
    is_admin = False
    # Who sees which entries in full (RB9): an instance-wide holder of `view modlog` every one; a holder on some
    # domains those about their domains, beside the public ones everyone sees. `?domain=` narrows to one domain.
    view_domains = domains_for('view modlog', current_user.get_id()) if current_user.is_authenticated else frozenset()
    domain_choices = picker_domains(view_domains)
    picked_domain = request.args.get('domain', 0, type=int)
    if picked_domain not in {domain_id for domain_id, _ in domain_choices}:
        picked_domain = 0

    arg_dict = {"low_bandwidth": low_bandwidth,
                "domain": picked_domain,
                "mod_action": mod_action,
                "suspect_user_name": suspect_user_name,
                "communities": community_id,
                "user_name": user_name}

    # Admins can see all of the modlog, everyone else can only see public entries
    modlog_entries = ModLog.query
    if mod_action:
        modlog_entries = modlog_entries.filter(ModLog.action == mod_action)
    if suspect_user_name:
        user = modlog_user(suspect_user_name)
        suspect_user_name = modlog_shown_name(suspect_user_name)
        if user:
            modlog_entries = modlog_entries.filter(ModLog.target_user_id == user.id)
            if view_domains is not None:
                # R3: an entry about content that is not open names no target user to this reader, unless it is about
                # a domain they may see the whole log of
                modlog_entries = modlog_entries.filter(or_(modlog_open_clause(), modlog_domain_clause(view_domains)))
    if user_name:
        # `user_name`, not `suspect_user_name`: this block filters by the
        # MODERATOR who acted, and it was searching for the suspect's name
        # instead -- a copy of the block above with one word left behind. With
        # no suspect named, `''.lower()` matched nobody, `user` stayed None,
        # and the fallback lookup by ap_id matches only remote accounts -- so
        # filtering the modlog by a local moderator's name silently returned
        # the whole unfiltered log.
        user = modlog_user(user_name)
        user_name = modlog_shown_name(user_name)
        if user:
            modlog_entries = modlog_entries.filter(ModLog.user_id == user.id)
    if community_id:
        modlog_entries = modlog_entries.filter(ModLog.community_id == community_id)

    if view_domains is None:
        is_admin = True
        can_see_names = True
    else:
        modlog_entries = modlog_entries.filter(or_(ModLog.public == True, modlog_domain_clause(view_domains)))
    if picked_domain:
        modlog_entries = modlog_entries.filter(modlog_domain_clause(frozenset({picked_domain})))
    modlog_entries = modlog_entries.order_by(desc(ModLog.created_at))
    if (unhidden := modlog_local_only_clause()) is not None:   # an entry names nothing hidden here (§3.4, F6)
        modlog_entries = modlog_entries.filter(unhidden)

    # Pagination
    modlog_entries = modlog_entries.paginate(page=page, per_page=100 if not low_bandwidth else 50, error_out=False)
    next_url = url_for('main.modlog', page=modlog_entries.next_num, **arg_dict) if modlog_entries.has_next else None
    prev_url = url_for('main.modlog', page=modlog_entries.prev_num, **arg_dict) if modlog_entries.has_prev and page != 1 else None

    # The entries on this page whose moderator's name, and whose reason, this reader may see
    page_ids = [entry.id for entry in modlog_entries.items]
    named_ids = set(page_ids) if view_domains is None else set(db.session.execute(
        select(ModLog.id).where(ModLog.id.in_(page_ids), modlog_domain_clause(view_domains))).scalars())
    reason_domains = domains_for('administer all communities', current_user.get_id()) \
        if current_user.is_authenticated else frozenset()
    reason_ids = set(page_ids) if reason_domains is None else set(db.session.execute(
        select(ModLog.id).where(ModLog.id.in_(page_ids), modlog_domain_clause(reason_domains))).scalars())

    instances = {instance.id: instance.domain for instance in Instance.query.filter(Instance.id.not_in(hidden_instance_ids()))}
    communities = {community.id: community.display_name()
                   for community in without_local_only_actors(Community.query.filter(Community.banned == False), Community)}
    community_trusted = db.session.execute(text('SELECT c.id FROM "community" as c INNER JOIN "instance" as i on c.instance_id = i.id WHERE i.trusted is true or i.id IN :hosted'),
                                           {'hosted': tuple(sorted(hosted_instance_ids()))}).scalars()

    return render_template('modlog.html',
                           title=_('Moderation Log'), modlog_entries=modlog_entries, can_see_names=can_see_names,
                           next_url=next_url, prev_url=prev_url, low_bandwidth=low_bandwidth,
                           instances=instances, is_admin=is_admin, communities=communities,
                           mod_action=mod_action, suspect_user_name=suspect_user_name, community_id=community_id,
                           user_name=user_name, community_trusted=list(community_trusted),
                           named_ids=named_ids, reason_ids=reason_ids, domain_choices=domain_choices,
                           picked_domain=picked_domain,
                           inoculation=inoculation[randint(0, len(inoculation) - 1)] if g.site.show_inoculation_block else None,
                           )


@bp.route("/modlog/search_suggestions", methods=['POST'])
# D1375. The page this serves is `@login_required_if_private_instance` -- the comment
# above `modlog()` records why: the modlog was the one page that answered 200 to an
# anonymous visitor where `/communities` and `/` redirect to the login. Its typeahead
# endpoint had no gate at all, so on a private instance `/modlog` answered 302 while
# this answered 200 and named users, five accounts per substring, to anybody. One
# control, a page and the endpoint it feeds, applied to the page.
@login_required_if_private_instance
def modlog_search_suggestions():
    q = request.form.get("suspect_user_name", "").lower()
    if q == '':
        q = request.form.get("user_name", "").lower()
    results = without_local_only_actors(User.query.filter(or_(User.ap_id.ilike(f"%{q}%"),
                                                              User.user_name.ilike(f"%{q}%"),
                                                              User.ap_profile_id.ilike(f"%{q}%"))), User).limit(5).all()
    # D1375. `f"<option value='{m.ap_id or m.user_name}'>"`. A user name is not a safe
    # HTML attribute value: nothing restricts the characters in a REMOTE actor's name
    # -- `actor_name_from_ap` strips it and cuts it to the column and does not filter
    # it -- so a peer publishing `preferredUsername: "x'><img src=x onerror=alert(1)>"`
    # had that stored verbatim, and this endpoint echoed it into a response
    # modlog.html swaps into the DOM with htmx. Measured: the body came back as
    # `<option value='x'><img src=x onerror=alert(1)>'>`, the tag having left the
    # attribute. Jinja autoescapes; this string never went through Jinja.
    return "".join(f"<option value='{escape(m.ap_id or m.user_name)}'>"
                   for m in results)


@bp.route('/about')
def about_page():
    cms_page = CmsPage.query.filter(CmsPage.url == '/about').first()
    if cms_page and (refusal := members_only_refusal(cms_page)):
        return refusal

    user_amount = users_total(instance_id=current_instance_id())
    MAU = active_month(instance_id=current_instance_id())
    posts_amount = local_posts(instance_id=current_instance_id())

    # a logged-out visitor is shown no local-only account (owner ruling 2026-10-21)
    admins = [user for user in admins_shown_on(current_storefront()) if not hidden_here(user)]   # RB12, O1
    staff = [user for user in Site.listed_role_holders() if not hidden_here(user)]
    domains_amount = db.session.execute(text('SELECT COUNT(*) as c FROM "domain" WHERE "banned" IS false')).scalar()
    community_amount = local_communities(instance_id=current_instance_id())
    instance = db.session.get(Instance, current_instance_id())

    # A search result and a link preview show the title and description: the page's own words where a CMS page gives
    # them, else the domain's About text, else its tagline and sidebar, as the home page does. Of a page or the About
    # text, only the first paragraph.
    branding = current_branding()
    summary = first_paragraph_text(cms_page.body_html) if cms_page else ''
    facts = _('%(site_name)s is a PieFed instance with %(users)d users and %(communities)d communities.',
              site_name=branding.name, users=user_amount, communities=community_amount)
    description = shorten_string(summary or first_paragraph_text(branding.about_html) or branding.description
                                 or html_to_text(branding.sidebar) or facts, 150)
    return render_template('about.html', user_amount=user_amount, mau=MAU, posts_amount=posts_amount,
                           domains_amount=domains_amount, community_amount=community_amount, instance=instance,
                           admins=admins, staff=staff, cms_page=cms_page,
                           title=_('About %(site_name)s', site_name=branding.name), description=description,
                           canonical=site_page_base() + '/about', json_ld=site_json_ld(branding))


@bp.route('/privacy')
def privacy():
    cms_page = CmsPage.query.filter(CmsPage.url == '/privacy').first()
    if cms_page:
        return members_only_refusal(cms_page) or render_template('cms_page.html', page=cms_page,
                                                                  **cms_page_head(cms_page))
    return render_template('privacy.html')


@bp.route('/login')
def login():
    return redirect(url_for('auth.login'))


@bp.route('/robots.txt')
def robots():
    resp = make_response(anoobis_challenge.robots_text())
    resp.mimetype = 'text/plain'
    if current_user.is_anonymous:
        anoobis_challenge.note_robots()   # a classifier lists clients that read it and then ignore it
    return resp


# security.txt (RFC 9116) names this domain's own contact, its Site page `contact_email`, never a fixed address: the
# template used to give upstream's, so every instance sent security reports to someone else. Expires is required; the
# file is made on each request from the live contact, so it runs a fixed period ahead, under the RFC's one-year limit.
SECURITY_TXT_VALID_DAYS = 180


def security_contact(contact_email: str | None) -> str | None:
    """The Contact line's URI for a Site page contact: an email address as a mailto: URI, an https: URL as it is.
    Anything else -- empty, spaces or line breaks (which would inject fields), another scheme -- is no contact."""
    value = (contact_email or '').strip()
    if not value or any(c.isspace() for c in value):
        return None
    if value.lower().startswith('mailto:'):
        value = value[len('mailto:'):]
    if value.lower().startswith('https://'):
        return value
    local, at, domain = value.partition('@')
    if at and local and '.' in domain and '/' not in value and ':' not in value:
        return f'mailto:{value}'
    return None


@bp.route('/.well-known/security.txt')
def security():
    # the domain's own address: a sister that set none publishes none, never the default domain's (as /api/v2/instance)
    contact = security_contact(own_value(current_storefront(), 'contact_email'))
    if contact is None:
        abort(404)   # no contact to name: better no file than one that sends reports nowhere, or elsewhere
    expires = (utcnow() + timedelta(days=SECURITY_TXT_VALID_DAYS)).strftime('%Y-%m-%dT00:00:00Z')
    resp = make_response(render_template('security.txt', contact=contact, expires=expires,
                                         canonical=url_for('main.security', _external=True, _scheme='https')))
    resp.mimetype = 'text/plain'
    return resp


def sitemap_cache_key() -> str:
    """The sitemap's cache key: its storefront's, and whether that domain requires login to browse, so a domain made
    members-only (or open again) is answered for its new state at once, never from a copy cached for the old one."""
    return storefront_cache_key() + ('#members-only' if login_required_here() else '')


@bp.route('/sitemap.xml')
@cache.cached(timeout=6000, key_prefix=sitemap_cache_key)
def sitemap():
    if login_required_here():
        # Only what a logged-out reader may open (owner, 2026-12-14): the profiles members list in search
        # (app.profile_search) and the About page, unless an admin made it members-only. Its posts, communities and
        # home page ask for a login, so a crawler is not sent to them.
        about = CmsPage.query.filter(CmsPage.url == '/about').first()
        pages = [] if about is not None and about.members_only or not serves_site_pages() else [('/about', None)]
        resp = make_response(render_template('sitemap.xml', posts=[], communities=[], pages=pages,
                                             profile_names=listed_profile_names(), current_app=current_app))
        resp.mimetype = 'text/xml'
        return resp

    posts = Post.query.join(Community, Post.community_id == Community.id).filter(
        Post.from_bot == False, Post.deleted == False, Post.status > POST_STATUS_REVIEWING,
        Post.instance_id == current_instance_id(), Post.indexable == True, Community.private == False, Community.local_only == False,
        listable_clause(Post))
    posts = without_local_only(posts, Post, visible=False)   # even for a logged-in crawler: one cached copy for all
    posts = posts.order_by(desc(Post.posted_at)).limit(500)

    # This domain's own public communities, under the same rules as its posts: a crawler is never signed in.
    communities = Community.query.filter(
        Community.instance_id == current_instance_id(), Community.ap_id == None, Community.banned == False,
        Community.private == False, Community.local_only == False)
    communities = without_local_only_actors(communities, Community, visible=False)
    communities = communities.order_by(Community.name).limit(500)

    # The pages every visitor starts from, before any post exists to list (an empty sitemap tells a crawler nothing), and
    # the site's own help pages, each with when its text last changed where that is known. Only on the default domain:
    # every other domain serves the same pages with their canonical link on it (site_page_base), and a sitemap lists
    # only canonical URLs.
    pages = [('/', None), ('/about', None), ('/communities', None), *public_help_pages()] \
        if serves_site_pages() else []

    resp = make_response(render_template('sitemap.xml', posts=posts, communities=communities, pages=pages,
                                         profile_names=listed_profile_names(), current_app=current_app))
    resp.mimetype = 'text/xml'
    return resp


@bp.route('/rsl.xml')
def rsl():
    if current_app.config['ALLOW_AI_CRAWLERS']:
        abort(404)
    resp = make_response(render_template('rsl.xml'))
    resp.mimetype = 'text/xml'
    return resp


@bp.route('/keyboard_shortcuts')
def keyboard_shortcuts():
    return render_template('keyboard_shortcuts.html')


@bp.route('/replay_inbox')
@login_required
def replay_inbox():

    request_json = {}
    """
    request_json = {"@context": ["https://join-lemmy.org/context.json", "https://www.w3.org/ns/activitystreams"],
                    "actor": "https://lemmy.lemmy/u/doesnotexist",
                    "cc": [],
                    "id": "https://lemmy.lemmy/activities/delete/5d42c8bf-cc60-4d2c-a3b5-673ddb7ce64b",
                    "object": "https://lemmy.lemmy/u/doesnotexist",
                    "to": ["https://www.w3.org/ns/activitystreams#Public"],
                    "type": "Delete"}
    """

    replay_inbox_request(request_json)

    return 'ok'


@bp.route('/honey')
@bp.route('/honey/<whatever>')
def honey_pot(whatever=None):
    if current_user.is_authenticated:
        return ''
    else:
        do_not_track = ['image', 'audio', 'video']
        if request.headers.get('Sec-Fetch-Dest', '') in do_not_track or request.headers.get('Accept', '').startswith('image/'):
            return ''
    if is_onion_request():
        # Every onion visitor shares the tor container's address, so banning it would ban them all. The session is
        # what identifies this visitor: end it, and record nothing against the address.
        session.clear()
        return gibberish(100)
    ip = ip_address()
    key = f"honeypot:{ip}"

    now = time.time()
    score = now
    member = str(now)  # unique enough for repeated entries

    added = app_pkg.state_redis_client.zadd(key, {member: score})

    if added == 1 and app_pkg.state_redis_client.ttl(key) == -1:
        app_pkg.state_redis_client.expire(key, 86400)  # auto-expire key after 24h of inactivity

    # Remove entries older than 24 hours
    app_pkg.state_redis_client.zremrangebyscore(key, 0, now - 86400)

    # Count recent events
    count = app_pkg.state_redis_client.zcount(key, now - 86400, now)

    if count >= 3:
        app_pkg.state_redis_client.set(f"ban:{ip}", 1, ex=86400 * 7 * 4)  # ban scraper for 4 weeks

    record_trap_hit()
    if anoobis_challenge.note_honeypot():
        record_verdict(anoobis_challenge.Verdict(anoobis_challenge.MALICIOUS, ('honeypot',)))
        if anoobis_challenge.tarpit_url():
            return redirect(anoobis_challenge.tarpit_url())
    return gibberish(100)


@bp.route('/test')
@debug_mode_only
def test():
    #refresh_instance_chooser()
    #p = Post.query.get(42)
    #p.delete_dependencies()
    #db.session.delete(p)
    #db.session.commit()
    return markdown_to_html('Testing!\n\n![an image :: width=50](https://piefed.social/static/media/logo_8p7en.svg, https://media.piefed.social/posts/up/TR/upTRjfvFt2ma0hz.webp)\n\nthere we go')

    community = db.session.get(Community, 33)
    announce_activity = {
        'actor': community.ap_profile_id,
        'id': f'xyz{gibberish()}',
        'object': {
            'actor': 'https://piefed.rimu.geek.nz/u/rimu',
            'id': f'xyz2{gibberish()}',
            'object': 'https://piefed.ngrok.app/u/rimu',
            'type': 'Like',
        },
        'type': 'Announce',
    }

    send_async = []
    send_async.append(HttpSignature.signed_request('https://piefed.ngrok.app/inbox', announce_activity,
                                                   community.private_key,
                                                   community.profile_id() + '#main-key',
                                                   send_via_async=True))

    # send announce_activity via redis pub/sub to piefed_notifs service
    app_pkg.redis_client.publish("http_posts:activity", json.dumps({'urls': [url[0] for url in send_async],
                                                            'headers': [url[1] for url in send_async],
                                                            'data': send_async[0][2].decode('utf-8')}))

    return 'Done'
    user_id = 1
    r = get_redis_connection()
    r.publish(f"notifications:{user_id}", json.dumps({'num_notifs': randint(1, 100)}))
    current_user.unread_notifications = randint(1, 100)
    db.session.commit()
    return 'Done'

    user = db.session.get(User, 1)
    send_registration_approved_email(user)

    markdown = """What light novels have you read in the past week? Something good? Bad? Let us know about it.

And if you want to add your score to the database to help your fellow Bookworms find new reading materials you can use the following template:

><Book Title and Volume> Review Goes Here [5/10]"""

    return markdown_to_html(markdown)

    return ip_address()

    delete_activity = {
        "@context": "https://www.w3.org/ns/activitystreams",
        "actor": "https://ioc.exchange/users/haiviittech",
        "id": "https://ioc.exchange/users/haiviittech#delete",
        "object": "https://ioc.exchange/users/haiviittech",
        "to": [
            "https://www.w3.org/ns/activitystreams#Public"
        ],
        "type": "Delete"
    }

    r = db.session.get(User, 1)

    ld = LDSignature.create_signature(delete_activity, r.private_key, r.public_url() + '#main-key')
    delete_activity.update(ld)

    LDSignature.verify_signature(delete_activity, r.public_key)

    # for community in Community.query.filter(Community.content_retention != -1):
    #    for post in community.posts.filter(Post.posted_at < utcnow() - timedelta(days=Community.content_retention)):
    #        post.delete_dependencies()

    return 'done'

    md = "::: spoiler I'm all for ya having fun and your right to hurt yourself.\n\nI am a former racer, commuter, and professional Buyer for a chain of bike shops. I'm also disabled from the crash involving the 6th and 7th cars that have hit me in the last 170k+ miles of riding. I only barely survived what I simplify as a \"broken neck and back.\" Cars making U-turns are what will get you if you ride long enough, \n\nespecially commuting. It will look like just another person turning in front of you, you'll compensate like usual, and before your brain can even register what is really happening, what was your normal escape route will close and you're going to crash really hard. It is the only kind of crash that your intuition is useless against.\n:::"

    return markdown_to_html(md)

    users_to_notify = User.query.join(Notification, User.id == Notification.user_id).filter(
        User.ap_id == None,
        Notification.created_at > User.last_seen,
        Notification.read == False,
        User.email_unread_sent == False,  # they have not been emailed since last activity
        User.email_unread == True  # they want to be emailed
    ).all()

    for user in users_to_notify:
        notifications = Notification.query.filter(Notification.user_id == user.id, Notification.read == False,
                                                  Notification.created_at > user.last_seen).all()
        if notifications:
            # Also get the top 20 posts since their last login
            posts = Post.query.join(CommunityMember, Post.community_id == CommunityMember.community_id).filter(
                CommunityMember.is_banned == False, listable_clause(Post))
            posts = posts.filter(CommunityMember.user_id == user.id)
            if user.ignore_bots == 1:
                posts = posts.filter(Post.from_bot == False)
            if user.ignore_reposters == 1:
                posts = posts.filter(Post.from_reposter == False)
            if user.hide_nsfl == 1:
                posts = posts.filter(Post.nsfl == False)
            if user.hide_nsfw == 1:
                posts = posts.filter(Post.nsfw == False)
            domains_ids = blocked_domains(user.id)
            if domains_ids:
                posts = posts.filter(or_(Post.domain_id.not_in(domains_ids), Post.domain_id == None))
            posts = posts.filter(Post.posted_at > user.last_seen).order_by(desc(Post.score))
            posts = posts.limit(20).all()

            # Send email!
            send_email(_('[%(name)s] You have unread notifications', name=brand_name(user)),
                       sender=from_header(mail_name(user), current_app.config["MAIL_FROM"]),
                       recipients=[user.email],
                       text_body=flask.render_template('email/unread_notifications.txt', user=user,
                                                       notifications=notifications),
                       html_body=flask.render_template('email/unread_notifications.html', user=user,
                                                       notifications=notifications,
                                                       posts=posts))
            user.email_unread_sent = True
            db.session.commit()

    return 'ok'


@bp.route('/communities_menu')
def communities_menu():
    if current_user.is_authenticated:
        favorites = shown_here(Community.query.filter(Community.id.in_(favorite_communities(current_user.id))).all())
    else:
        favorites = None
    # one entry per community name for a reader without instance details (plain community names spec)
    favorites, moderating, joined = plain_communities(favorites, shown_here(moderating_communities(current_user.get_id())),
                                                      shown_here(joined_communities(current_user.get_id())))
    return render_template('communities_menu.html',
                           moderating_communities=moderating,
                           joined_communities=joined,
                           **community_adding_rights(),
                           default_user_add_remote=get_setting("allow_default_user_add_remote_community", True),
                           favorite_communities=favorites
                           )


def feed_menus() -> dict:
    """The feed menus a page shows its reader: the view domain's instance feeds, and the reader's own and subscribed
    feeds, each narrowed to what this storefront shows (follow-up F6), after the cache."""
    signed_in = current_user.is_authenticated
    return {'menu_instance_feeds': shown_here(menu_instance_feeds(feed_view_domain().id)),
            'menu_my_feeds': shown_here(menu_my_feeds(current_user.id)) if signed_in else None,
            'menu_subscribed_feeds': shown_here(menu_subscribed_feeds(current_user.id)) if signed_in else None}


@bp.route('/explore_menu')
def explore_menu():
    return render_template('explore_menu.html', menu_topics=menu_topics(),
                           **feed_menus())


@bp.route('/topics_menu')
def topics_menu():
    moderating, joined = plain_communities(shown_here(moderating_communities(current_user.get_id())),
                                           shown_here(joined_communities(current_user.get_id())))
    return render_template('topics_menu.html', menu_topics=menu_topics(),
                           moderating_communities=moderating, joined_communities=joined)


@bp.route('/feeds_menu')
def feeds_menu():
    return render_template('feeds_menu.html',
                           **feed_menus(),
                           )


@bp.route('/share', methods=['GET', 'POST'])
def share():
    # `/share` is a public GET that anything can follow, and a request with no
    # `url` at all used to be `AttributeError: 'NoneType' object has no
    # attribute 'strip'` -- a 500, a logged traceback and a Sentry event, for a
    # request that is merely incomplete. A PWA share target sends a link as `text` when the sharing app has no url.
    url = request.args.get('url') or request.args.get('text')
    if not url:
        abort(400)
    url = remove_tracking_from_link(url.strip())
    form = ShareLinkForm()
    form.which_community.choices = select_choices(possible_communities())
    if form.validate_on_submit():
        community = db.session.get(Community, form.which_community.data) or abort(404)
        response = make_response(redirect(url_for('community.add_post', actor=community.link(), type='link', link=url,
                                                  title=request.args.get('title'))))
        response.set_cookie('cross_post_community_id', str(community.id), max_age=timedelta(days=28))
        response.delete_cookie('post_title')
        response.delete_cookie('post_description')
        response.delete_cookie('post_tags')
        response.delete_cookie('post_community')
        return response

    # D1386. `int(request.cookies.get(...))` -- the third reader of this cookie,
    # and the last unguarded one. `/share` is a PUBLIC route that anything can
    # follow, so a non-numeric cookie was `ValueError: invalid literal for int()
    # with base 10: 'abc'` and a 500, measured. The other two readers already
    # guard it: app/post/routes.py:2680 catches `(TypeError, ValueError)` and
    # checks the row resolves -- its comment names both failures -- and
    # `main.add_post` above was fixed as D1385. This is the same shape at the one
    # site neither round reached.
    #
    # Pre-selecting the last community is a convenience, so an unusable cookie
    # leaves the field empty rather than breaking the page.
    remembered = request.cookies.get('cross_post_community_id')
    if remembered and remembered.strip().isdigit():
        last_community = db.session.get(Community, int(remembered))
        if last_community is not None:
            form.which_community.data = last_community.id

    # D1387. These two queries feed `share.html`, which does
    # `posts_keyed_by_community[community.id]` -- so every community the first one
    # lists must have a post in the second one's dict. They did not agree: the
    # post query excludes `Post.microblog == False` and this one only excluded the
    # community NAMED 'microblogs'. A microblog post -- what a Mastodon Note with
    # no title becomes, in any community -- put its community in the list with no
    # entry in the dict, and the template raised
    # `UndefinedError: dict object has no element 1`. Measured: a 500 on a PUBLIC
    # route, for anyone sharing a link some microblog post already carries.
    communities = Community.query.filter_by(banned=False).join(Post).filter(Post.url == url, Post.deleted == False,
                                                                            Post.status > POST_STATUS_REVIEWING,
                                                                            Post.microblog == False,
                                                                            Post.from_bot == False,
                                                                            Post.from_reposter == False,
                                                                            Community.name != MICROBLOGS_COMMUNITY_NAME,
                                                                            visible_to_clause(Post, None))
    # and the posts below, so the two still agree; a logged-out visitor is shown no local-only community
    communities = without_local_only_actors(without_local_only(communities, Post), Community).all()
    posts_keyed_by_community = {}
    if len(communities):
        posts = Post.query.filter(Post.url == url, Post.deleted == False, Post.status > POST_STATUS_REVIEWING,
                                  Post.microblog == False, Post.from_bot == False, Post.from_reposter == False, visible_to_clause(Post, None))
        posts = without_local_only(posts, Post).all()
        for post in posts:
            posts_keyed_by_community[post.community_id] = post

    return render_template('share.html', form=form, title=request.args.get('title'), communities=communities,
                           posts_keyed_by_community=posts_keyed_by_community, url=url,
                           shared=shared_actor(url))   # a community, feed or person: offered first (calm reading §6)


@bp.route('/protocol_handler')
@login_required
def protocol_handler():
    """ handles the web+fedi:// protocol and redirects the viewer to the right place """
    q = request.args.get('to')
    if q:
        try:
            resp = get_resolve_object(None, {'q': q.replace('web+ap://', 'https://')}, user_id=current_user.id)
        except Exception:
            # `url=q`: the placeholder had no value to substitute, so the
            # visitor was shown the literal '%(url)s'.
            flash(_('Failed to look up %(url)s', url=q))
            return redirect(url_for('main.index'))

        if 'post' in resp:
            post = db.session.get(Post, resp['post']['post']['id'])
            return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id))
        if 'comment' in resp:
            return redirect(url_for('activitypub.comment_ap', comment_id=resp['comment']['comment']['id']))
        if 'community' in resp:
            return redirect(url_for('activitypub.community_profile', actor=resp['community']['community']['id']))
        if 'person' in resp:
            return redirect(url_for('activitypub.user_profile', actor=resp['person']['person']['id']))

        # Anything else the resolver answers -- a feed, say, or nothing at all
        # -- used to fall off the end of the view, and a view that returns None
        # is a 500 rather than "could not find that".
        flash(_('Failed to look up %(url)s', url=q))
        return redirect(url_for('main.index'))
    else:
        return render_template('protocol_handler.html', title=_('Protocol handler'))


@bp.route('/test_email')
@debug_mode_only
def test_email():
    if current_user.is_anonymous:
        email, account = request.args.get('email'), None   # an address with no account: the primary domain's mail
    else:
        email, account = current_user.email, current_user
    send_email(subject='This is a test email',
               sender=from_header(mail_name(account), current_app.config["MAIL_FROM"]),
               recipients=[email],
               text_body='This is a test email. If you received this, email sending is working!',
               html_body='<p>This is a test email. If you received this, email sending is working!</p>',
               reply_to=g.site.contact_email)
    return f'Email sent to {email}.'


@bp.route('/test_redis')
@debug_mode_only
def test_redis():
    if app_pkg.redis_client and app_pkg.redis_client.memory_stats():
        return 'Redis connection is ok'
    else:
        return 'Redis error'


@bp.route('/test_ip')
@debug_mode_only
def test_ip():
    return ip_address() + ' ' + request.headers.get('CF-Connecting-IP', 'CF-Connecting-IP is empty')


@bp.route('/test_s3')
@debug_mode_only
def test_s3():
    boto3_session = boto3.session.Session()
    s3 = boto3_session.client(
        service_name='s3',
        region_name=current_app.config['S3_REGION'],
        endpoint_url=current_app.config['S3_ENDPOINT'],
        aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
        aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
    )
    s3.upload_file('babel.cfg', current_app.config['S3_BUCKET'], 'babel.cfg')
    s3.delete_object(Bucket=current_app.config['S3_BUCKET'], Key='babel.cfg')
    return 'Ok'


@bp.route('/test_hashing')
@debug_mode_only
def test_hashing():
    hash = retrieve_image_hash(f'{current_app.config["SERVER_URL"]}/static/images/apple-touch-icon.png')
    if hash:
        return 'Ok'
    else:
        return 'Error'


@bp.route('/test_ldap')
@debug_mode_only
def test_ldap():
    try:
        # Test LDAP connection
        connection_result = test_ldap_connection()
        if not connection_result:
            return 'LDAP test failed: Could not connect to LDAP server. Check configuration.'

        # Test user sync with dummy data using random password
        random_password = f'testpass{randint(1000, 9999)}'
        sync_result = sync_user_to_ldap('testuser', 'test@example.com', random_password)

        return f'LDAP test successful. Connection: {connection_result}, Sync: {sync_result}'
    except Exception as e:
        return f'LDAP test failed: {str(e)}'


@bp.route('/test_ldap_login')
@debug_mode_only
def test_ldap_login():
    try:
        # Test user login with given user name and password
        login_result = login_with_ldap(request.args.get('user_name'), request.args.get('password'))

        return f'LDAP test results: {str(login_result is not False)}'
    except Exception as e:
        return f'LDAP test failed: {str(e)}'


@bp.route('/test_libretranslate')
@debug_mode_only
def test_libretranslate():
    lt = LibreTranslateAPI(current_app.config['TRANSLATE_ENDPOINT'], api_key=current_app.config['TRANSLATE_KEY'])
    return lt.translate('<p>Si vous lisez cela en anglais, alors la traduction a fonctionné!</p>', source='auto', target='en')


@bp.route('/find_voters')
@login_required
@permission_required('change instance settings')
def find_voters():
    user_ids = db.session.execute(text('SELECT id from "user" ORDER BY last_seen DESC LIMIT 5000')).scalars()
    voters = {}
    for user_id in user_ids:
        recently_downvoted = recently_downvoted_posts(user_id)
        if len(recently_downvoted) > 10:
            voters[user_id] = str(recently_downvoted)

    return str(find_duplicate_values(voters))


def find_duplicate_values(dictionary):
    # Create a dictionary to store the keys for each value
    value_to_keys = {}

    # Iterate through the input dictionary
    for key, value in dictionary.items():
        # If the value is not already in the dictionary, add it
        if value not in value_to_keys:
            value_to_keys[value] = [key]
        else:
            # If the value is already in the dictionary, append the key to the list
            value_to_keys[value].append(key)

    # Filter out the values that have only one key (i.e., unique values)
    duplicates = {value: keys for value, keys in value_to_keys.items() if len(keys) > 1}

    return duplicates


def verification_warning():
    if hasattr(current_user, 'verified') and not current_user.verified:
        flash(_('Please click the link in your email inbox to verify your account.'), 'warning')


def ap_application_cache_key() -> str:
    """activitypub_application's content type follows the Accept header (ap_media_type), so its cache entry does, and
    its URLs and key follow the domain asked (plan C3), so the entry is per domain too."""
    return f'view/activitypub_application/{current_storefront().domain}/{ap_media_type()}'


def activitypub_application():
    domain = federating_storefront()
    return _activitypub_application(domain)


@cache.cached(timeout=6, key_prefix=ap_application_cache_key)
def _activitypub_application(domain):
    base = domain_base_url(domain)
    site_name = domain_site_name(domain, g.site)
    application_data = {
        '@context': default_context(),
        'type': 'Application',
        'id': f"{base}/",
        'name': 'PieFed',
        # Both halves are nullable, and `Site()` with no arguments -- which is
        # what app/models.py and app/admin/routes.py fall back to when row 1 is
        # missing -- leaves them so. `None + ' - '` is a TypeError, and this is
        # the document every fediverse peer fetches when it first hears of this
        # instance, so a site whose tagline was never filled in answered its
        # introductions with a 500.
        # A sister domain's own tagline and logo where it set them (per-domain branding, spec §3.3), else today's
        'summary': ' - '.join(part for part in (site_name, own_value(domain, 'description') or g.site.description)
                              if part),
        'updated': ap_datetime(g.site.updated) if g.site.updated else None,
        'inbox': f"{base}/inbox",
        'outbox': f"{base}/site_outbox",
        'icon': {
            'type': 'Image',
            'url': f"{base}{own_value(domain, 'logo') or '/static/images/piefed_logo_icon_t_75.png'}"
        },
        'publicKey': {
            'id': f"{base}/#main-key",
            'owner': f"{base}/",
            'publicKeyPem': instance_actor_public_key(domain)
        }
    }
    application_data.update(_site_published())
    application_data = {key: value for key, value in application_data.items() if value is not None}
    resp = jsonify(application_data)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', 'public, max-age=30')
    resp.headers.set('Vary', 'Accept')
    return resp


def _site_published() -> dict:
    """The instance actors' `published`: when the site was created. Lemmy 0.19 cannot read an instance actor without
    one (its `Instance` type requires it, tests/test_ap_contract_lemmy_served.py). Left out, rather than a 500, when a
    `Site()` that was never saved has no date."""
    return {'published': ap_datetime(g.site.created_at)} if g.site.created_at else {}


# instance actor (literally uses the word 'actor' without the /u/)
# required for interacting with instances using 'secure mode' (aka authorized fetch)
# Each federating domain has its own (plan C3): its id, name and key are the domain's the request came in on.
@bp.route('/actor', methods=['GET'])
def instance_actor():
    domain = federating_storefront()
    base, actor = domain_base_url(domain), instance_actor_url(domain)
    application_data = {
        '@context': default_context(),
        'type': 'Application',
        'id': actor,
        'preferredUsername': domain_authority(domain),
        # Castopod stores a follower from `name` without checking it exists, and refuses the
        # Follow when it is absent (interop D24: the instance actor follows synced podcasts)
        'name': domain_authority(domain),
        'url': f"{base}/about",
        'manuallyApprovesFollowers': True,
        'inbox': f"{actor}/inbox",
        'outbox': f"{actor}/outbox",
        'publicKey': {
            'id': f"{actor}#main-key",
            'owner': actor,
            'publicKeyPem': instance_actor_public_key(domain)
        },
        'endpoints': {
            'sharedInbox': f"{base}/inbox",
        },
        **_site_published(),
    }
    resp = jsonify(application_data)
    resp.content_type = ap_media_type()
    return resp


@bp.route('/actor/outbox', methods=['GET'])
def instance_actor_outbox():
    """The outbox /actor advertises (S3.1). The instance actor publishes nothing, so it is empty, but it exists:
    peers that dereference an advertised outbox got 404 before."""
    outbox = paged_outbox(f"{instance_actor_url(federating_storefront())}/outbox", 0, lambda offset, limit: [])
    resp = jsonify(outbox)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
    return resp


@bp.route('/site_outbox', methods=['GET'])
def site_outbox():
    """The outbox the site document at / advertises. Like the instance actor's, it publishes nothing, so it is empty."""
    outbox = paged_outbox(f"{domain_base_url(federating_storefront())}/site_outbox", 0, lambda offset, limit: [])
    resp = jsonify(outbox)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
    return resp


@bp.route('/service_worker.js', methods=['GET'])
def service_worker():
    js_path = os.path.join('static', 'service_worker.js')
    response = make_response(send_file(js_path, mimetype='text/javascript'))
    response.headers['Cache-Control'] = 'public, max-age=86400'  # cache for 1 day
    return response


@bp.route('/favicon.ico', methods=['GET'])
def favicon():
    # Some browsers and a lot of bots request /favicon.ico at the root regardless of the <link rel="icon"> tags in base.html.
    logo = current_branding().logo_16   # the storefront's own, when it is a file here; else the default favicon.ico
    if logo and logo.startswith('/static/'):
        return send_from_directory(current_app.static_folder, logo[len('/static/'):])
    return send_from_directory(os.path.join(current_app.static_folder, 'images'), 'favicon.ico')


# intercept requests for the PWA manifest.json and provide platform specific ones
@bp.route('/manifest.json', methods=['GET'])
@bp.route('/static/manifest.json', methods=['GET'])
def static_manifest():
    g.site = db.session.get(Site, 1)
    def get_manifest_for_os(os_family):
        base_dir = 'app/static/pwa_manifests'
        if os_family == 'mac os x':
            path = os.path.join(base_dir, 'ios', 'manifest.json')
        else:
            path = os.path.join(base_dir, os_family, 'manifest.json')
        return path if os.path.exists(path) else os.path.join(base_dir, 'default', 'manifest.json')

    try:
        res = uaparse(request.user_agent.string)
        manifest_path = get_manifest_for_os(res.os.family.lower())
    except Exception:
        manifest_path = os.path.join('app/static/pwa_manifests/default/manifest.json')

    with open(manifest_path, 'r') as f:
        manifest = json.load(f)

    # Modify manifest
    manifest['id'] = f'{storefront_url()}'
    # The request host's branding, with the pages' fallback to Site's (per-domain branding, spec §3.3)
    branding = current_branding()
    manifest['name'] = branding.name if branding.name else 'PieFed'
    manifest['description'] = branding.description

    # Update icons to use custom logos with fallbacks. A sister domain with a logo of its own has its own icons, which
    # its logo upload made (app/admin/routes.py). An SVG upload makes none, as the site's does, and so has PieFed's,
    # never the SVG under a PNG type, nor the default domain's icons beside the domain's own logo.
    domain = current_storefront()
    if own_value(domain, 'logo'):
        logo_512, logo_192 = own_value(domain, 'logo_512'), own_value(domain, 'logo_192')
    else:
        logo_512, logo_192 = get_setting('logo_512', ''), get_setting('logo_192', '')
    logo_512 = onion_url(domain, logo_512)   # the onion's never off the onion
    logo_192 = onion_url(domain, logo_192)
    
    # Update the icons array
    for icon in manifest.get('icons', []):
        if icon.get('sizes') == '192x192':
            icon['src'] = logo_192 if logo_192 else '/static/images/piefed_logo_icon_t_192.png'
        elif icon.get('sizes') == '512x512':
            icon['src'] = logo_512 if logo_512 else '/static/images/piefed_logo_icon_t_512.png'

    # S3 media url
    if store_files_in_s3():
        manifest['scope_extensions'] = [{"type": "origin", "origin": current_app.config['S3_PUBLIC_URL']}]

    # Build response with cache headers
    response = make_response(jsonify(manifest))
    # Cache for 1 hour on the client, prevent public/shared caching because we detect the user agent
    response.headers['Cache-Control'] = 'private, max-age=3600'

    return response


@bp.route('/feeds', methods=['GET', 'POST'])
@login_required_if_private_instance
def list_feeds():
    # default to no public feeds
    server_has_feeds = False
    search_param = request.args.get('search', '')

    if is_activitypub_request():
        # the domain asked tells other servers its own feeds, whoever's session came with the request
        served = federating_storefront()   # the onion lists none to another server
        # never a feed that does not exist to other servers (ruling a2): an onion one, or one an onion account owns
        public_feeds = feed_tree_public(search_param or None, served, signed_in=False)   # = federating_feed_clause
        site_data = lemmy_site_data(served)
        feeds_list = [f"{domain_base_url(served)}/f/{f['feed'].machine_name}" for f in public_feeds
                      if f['feed'].is_local()]
        site_data['site_view']['public_feeds'] = feeds_list
        site_data['site_view']['counts']['public_feeds'] = len(feeds_list)
        resp = jsonify(site_data)
        resp.content_type = ap_media_type()
        return resp

    if search_param == '':
        # find all the feeds marked as public
        public_feeds = feed_tree_public(domain=feed_view_domain())
    else:
        # find all the feeds marked as public that match the search param
        public_feeds = feed_tree_public(search_param, feed_view_domain())

    if len(public_feeds) > 0:
        server_has_feeds = True

    # render the page
    return render_template('feed/public_feeds.html', server_has_feeds=server_has_feeds,
                           public_feeds_list=public_feeds,
                           subscribed_feeds=subscribed_feeds(current_user.get_id()),
                           search_hint=search_param)


@bp.route('/explore')
@login_required_if_private_instance
def explore():
    topics = topic_tree()
    return render_template('explore.html', topics=topics, **feed_menus())


# RSS feed of the home page
@bp.route('/index/feed', methods=['GET'])
@bp.route('/index/feed/<feed_type>', methods=['GET'])
#@cache.cached(timeout=600, query_string=True)   # off: a private instance is checked inline on every request (tests/test_private_instance_rss.py)
@as_rss_reader
def index_rss(feed_type=None):
    if feed_type not in (None, 'local', 'popular', 'all', 'subscribed'):
        abort(404)   # not a feed this site has; it also keeps the segment out of the ETag header

    # Refuse first, then answer conditionally. The 304 used to be computed
    # ABOVE this check, so a caller holding an ETag from before the instance
    # was made private -- or one guessed, since it is `home_{feed_type}_{host}_{site_last_active()}`
    # -- got `304 Not Modified` where a fresh request got 404. That is an
    # access check a conditional request walks past, and it is the same defect
    # this campaign fixed in app/community/routes.py's community feed.
    # R219: on a private instance a member's RSS token opens the feed; anyone else still gets 404. as_rss_reader has
    # made the token's account (rss_token_user) the current user, or the anonymous one: never the session's
    user = current_user if current_user.is_authenticated else None
    if login_required_here() and user is None:
        abort(404)

    # If nothing has changed since their last visit, return HTTP 304
    # the local feed's domains are in it: widening or narrowing them changes the feed without new content
    scope = '-'.join(str(i) for i in local_feed_instance_ids())
    current_etag = f"home_{feed_type or 'local'}_{storefront_host()}_{scope}_{site_last_active()}"
    if request_etag_matches(current_etag):
        return return_304(current_etag, 'application/rss+xml')

    # D1356: `rss_token_user` refuses a banned or deleted account's token -- three of the four
    # conditions `authorise_api_user` applies to a JWT; `verified` is deliberately not one,
    # since an instance with email verification off has legitimate unverified accounts.
    current_user_is_authenticated = user is not None

    community_ids = [-1]
    low_quality_filter = 'AND c.low_quality is false' if current_user_is_authenticated and user.hide_low_quality else ''

    if feed_type is None:
        feed_type = 'local'

    # D1419. The chain used to open `if feed_type == 'subscribed' and ...` followed by
    # `elif feed_type == 'local' or not current_user_is_authenticated:`, so the second arm
    # swallowed EVERY feed type a reader without a token asked for. `/index/feed/popular`
    # and `/index/feed/all` both answered with the local feed while still titling
    # themselves 'Popular' and 'All', and the anonymous branch of the popular query below
    # was unreachable code that had never run.
    #
    # Ordering by `feed_type` first, and letting the authentication test decide only which
    # SQL each type uses, gives a reader the feed they named. `subscribed` is the one type
    # that genuinely requires a token, so it still falls through to `local` without one.
    if feed_type == 'subscribed' and current_user_is_authenticated:
        community_ids = db.session.execute(text(
            'SELECT id FROM community as c INNER JOIN community_member as cm ON cm.community_id = c.id WHERE cm.is_banned is false AND cm.user_id = :user_id'),
                                           {'user_id': user.id}).scalars()
    elif feed_type == 'popular':
        if not current_user_is_authenticated:
            community_ids = db.session.execute(
                text('SELECT id FROM community as c WHERE c.show_popular is true and c.private is false AND c.low_quality is false')).scalars()
        else:
            community_ids = db.session.execute(
                text(f'SELECT id FROM community as c WHERE c.private is false AND c.show_popular is true {low_quality_filter}')).scalars()
    elif feed_type == 'all':
        community_ids = [-1]  # Special value to indicate 'All'
    elif feed_type == 'local' or feed_type == 'subscribed':
        community_ids = db.session.execute(
            text(f'SELECT id FROM community as c WHERE c.private is false AND {local_feed_instances_sql()} AND {local_feed_sql()} {low_quality_filter}')).scalars()

    community_ids = list(community_ids)

    post_ids = get_deduped_post_ids('', community_ids, 'new',   # '': a feed is never paged, so no result to keep
                                    include_following=feed_type == 'subscribed' and current_user_is_authenticated,
                                    show_local_only=current_user_is_authenticated,   # the token's answer
                                    public_only=True)   # a token is a bearer secret: see get_deduped_post_ids
    post_ids = paginate_post_ids(post_ids, 0, page_length=50)
    posts = post_ids_to_models(post_ids, 'new').all()

    server_url = storefront_url()   # the visitor's storefront
    branding = current_branding()
    description = shorten_string(branding.description, 150) if branding.description else ' '
    image = f"{server_url}{branding.logo}" if branding.logo\
                      else f"{server_url}/static/images/apple-touch-icon.png"
    feed = RSSFeed(title = f'{domain_site_name(current_storefront(), g.site)} - {feed_type.capitalize()}',
                   link = server_url,
                   description = description,
                   logo = image,
                   self_link = f"{server_url}/feed"
                 )

    if language := request.args.get('lang'):  # filter by language
        posts = [post for post in posts if post.language_code() == language]

    response = make_response(feed.create_feed(posts, server_url))
    response.headers.set('Content-Type', 'application/rss+xml')
    response.headers.add_header('ETag', quoted_etag(current_etag))
    response.headers.add_header('Cache-Control', f'public, max-age={calculate_rss_cache_timeout(posts)}')
    return response


STATISTICS_PAGE_LENGTH = 100   # instances on one page of /statistics; half that for low bandwidth


@bp.route('/statistics')
@bp.route('/statistics/<software>')
@login_required_if_private_instance
def statistics(software=''):
    page = request.args.get('page', 1, type=int)
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'
    software = software or request.args.get('software', '')
    if software == '':
        title = _('Statistics')
    else:
        title = _('Statistics for %(software)s', software=software)

    local_instance = db.session.get(Instance, 1)
    if local_instance.active_1mo is None or local_instance.updated_at < utcnow() - timedelta(days=1):
        local_instance.active_1mo = active_month()
        local_instance.updated_at = utcnow()
        local_instance.version = VERSION
        db.session.commit()

    # a local-only domain's row is listed on its own storefront only (plan C2 task 6, hidden_instance_ids)
    instances = Instance.query.filter(Instance.gone_forever == False, Instance.active_1mo != None, Instance.active_1mo > 0,
                                      Instance.id.not_in(hidden_instance_ids()))
    if software:
        software = software.strip().lower()
        instances = instances.filter(func.lower(Instance.software) == software)

    instances = instances.order_by(desc(Instance.active_1mo))

    # Pagination. The software only when there is one: an empty one built /statistics/?page=2, which is no page;
    # low bandwidth is the reader's cookie, not a parameter
    arg_dict = {"software": software} if software else {}

    per_page = STATISTICS_PAGE_LENGTH if not low_bandwidth else max(1, STATISTICS_PAGE_LENGTH // 2)
    instances = instances.paginate(page=page, per_page=per_page, error_out=False)
    # v1.8.10 linked these to main.modlog
    next_url = url_for('main.statistics', page=instances.next_num, **arg_dict) if instances.has_next else None
    prev_url = url_for('main.statistics', page=instances.prev_num, **arg_dict) if instances.has_prev and page != 1 else None

    response = make_response(render_template('statistics.html', title=title, instances=instances,
                                             next_url=next_url, prev_url=prev_url, software=software))
    if not current_app.debug:
        # a signed-in reader's page carries their account's menu, so only an anonymous one may sit in a shared cache;
        # theirs keeps the private no-store the after-request hook gives (v1.8.10 added a second, public header)
        if current_user.is_anonymous:
            response.headers.set('Cache-Control', 'public, max-age=3600')
    return response


@bp.route('/r/random')
@bp.route('/random')
@login_required_if_private_instance
def random():
    if blocked := blocked_or_banned_instances(current_user.get_id()):
        sql = """select c.id from "community" c
                inner join instance i on c.instance_id = i.id
                where c.banned is false and i.gone_forever is false and c.post_count > 0 and c.private is false
                and i.id not in :blocked_instances and c.nsfw is false
                order by random()
                limit 1"""
        community_id = db.session.execute(text(sql), {'blocked_instances': tuple(blocked)}).scalar_one_or_none()
    else:
        sql = """select c.id from "community" c
                        inner join instance i on c.instance_id = i.id
                        where c.banned is false and i.gone_forever is false and c.post_count > 0 and c.private is false
                        order by random()
                        limit 1"""
        community_id = db.session.execute(text(sql)).scalar_one_or_none()
    if community_id:
        community = db.session.get(Community, community_id)
        flash(Markup(_('<a href="/r/random">Try another random community</a>')))
        return redirect(url_for('activitypub.community_profile', actor=community.link()))
    else:
        return render_template('generic_message.html', title=_('Sorry'), message=_('No communities found.'))


@bp.route('/r/randnsfw')
@bp.route('/r/randomnsfw')
@bp.route('/randomnsfw')
@login_required_if_private_instance
def random_nsfw():
    if blocked := blocked_or_banned_instances(current_user.get_id()):
        sql = """select c.id from "community" c
                inner join instance i on c.instance_id = i.id
                where c.banned is false and i.gone_forever is false and c.nsfw is true and c.post_count > 0 and c.private is false
                and i.id not in :blocked_instances
                order by random()
                limit 1"""
        community_id = db.session.execute(text(sql), {'blocked_instances': tuple(blocked)}).scalar_one_or_none()
    else:
        sql = """select c.id from "community" c
                inner join instance i on c.instance_id = i.id
                where c.banned is false and i.gone_forever is false and c.nsfw is true and c.post_count > 0 and c.private is false
                order by random()
                limit 1"""
        community_id = db.session.execute(text(sql)).scalar_one_or_none()
    if community_id:
        community = db.session.get(Community, community_id)
        flash(Markup(_('<a href="/r/randnsfw">Try another random community</a>')))
        return redirect(url_for('activitypub.community_profile', actor=community.link()))
    else:
        return render_template('generic_message.html', title=_('Sorry'), message=_('No communities found.'))


@bp.route('/content_warning')
def content_warning():
    next_url = referrer()
    message = """
    This website contains age-restricted materials including nudity and explicit depictions of sexual activity.

    By entering, you affirm that you are at least 18 years of age or the age of majority in the jurisdiction you are accessing the website from and you consent to viewing sexually explicit content.
    """
    resp = make_response(render_template('content_warning.html', title=_('Content warning'), message=message, next_url=next_url))
    resp.headers.set('Vary', 'Accept, Cookie, Accept-Language')
    resp.headers.set('Cache-Control', 'private, max-age=1, must-revalidate')
    return resp


@bp.route('/anoobis')
def anoobis():
    next = request.args.get('next')
    if next is None:
        return ''
    # D1359. This was a second implementation of the origin check, and a weaker
    # one: `f.host is None` accepts everything furl reads as having no authority,
    # and a browser does not agree with furl about what that means. The template
    # puts this value in `location.href`, so each of these was an open redirect on
    # a page whose whole job is to bounce an anonymous visitor onward -- measured
    # against furl:
    #
    #   \\evil.test/x      host=None          browsers fold \ to /, so this is
    #                                          //evil.test/x -- protocol-relative
    #   /\evil.test        host=None          the same, as /\ -> //
    #   https:/\evil.test  host=None, https   -> https://evil.test
    #   http:evil.test     host=None, http    scheme-relative; Chrome resolves it
    #                                          as http://evil.test/
    #
    # `is_safe_redirect_target` is THE origin check -- `back()` and all three of
    # `referrer()`'s sources already go through it, and its own docstring names the
    # back()/referrer() divergence that having two implementations produced. It
    # rejects all four, accepts a relative path and this server's own host, and
    # honours the admin's `redirect_policy` as every other redirect does.
    if next and is_safe_redirect_target(next):
        if current_user.is_anonymous:
            anoobis_challenge.note_challenged()
        trap = anoobis_challenge.classifier_configured() and bool(anoobis_challenge.tarpit_url())
        return render_template('anoobis.html', next=next, challenge=anoobis_challenge.issue_challenge(),
                               trap=anoobis_challenge.trap_token() if trap else None)
    else:
        # abort(403), which is what the line below the raise always meant. The
        # raise turned a refused open-redirect attempt -- the guard working --
        # into a 500 and a Sentry event, with the attacker's own host echoed
        # into the message, and left the abort unreachable behind it.
        abort(403)


@bp.route('/anoobis/pass')
@limiter.limit('20 per 1 minutes')
def anoobis_pass():
    """The challenge page's answer (app/anoobis.py): a solved challenge sets the signed pass cookie and goes on to
    `next`. A wrong, stale or forged one gets a fresh challenge for the same `next`; an unsafe `next` is refused, as
    on the challenge page."""
    next = request.args.get('next') or '/'
    if not is_safe_redirect_target(next):
        abort(403)
    if not anoobis_challenge.verify(request.args.get('token'), request.args.get('nonce')):
        return redirect(url_for('main.anoobis', next=next))
    if current_user.is_anonymous:
        anoobis_challenge.note_passed()
    response = redirect(next)
    response.set_cookie(anoobis_challenge.COOKIE, anoobis_challenge.pass_token(),
                        max_age=anoobis_challenge.PASS_MAX_AGE, httponly=True, samesite='Lax',
                        secure=cookie_secure(current_app.config['SESSION_COOKIE_SECURE']))
    return response


@bp.route('/anoobis/more')
def anoobis_more():
    """The challenge page's hidden link (app/anoobis.py), disallowed in robots.txt: only a crawler that reads links a
    person never sees and ignores robots.txt comes here. It goes to the tarpit and the classifier lists it. Without a
    classifier and a tarpit there is no link, and this is a 404; so is a link whose token was not issued to this
    client in the last CHALLENGE_MAX_AGE (a copy posted elsewhere)."""
    if not (anoobis_challenge.classifier_configured() and anoobis_challenge.tarpit_url()):
        abort(404)
    if current_user.is_authenticated or anoobis_challenge.passed():
        return redirect('/')
    if not anoobis_challenge.trap_token_valid(request.args.get('t')) or not anoobis_challenge.note_trap():
        abort(404)
    record_verdict(anoobis_challenge.Verdict(anoobis_challenge.MALICIOUS, ('trap',)))
    return redirect(anoobis_challenge.tarpit_url())


@bp.route('/usage/script', methods=['POST'])
def usage_script():
    """app/static/js/usage_beacon.js: a signed-out browser ran the page's script (app/usage_stats.py)."""
    record_script_run()
    return '', 204


@bp.route('/bot_challenge/<uuid>')
@bp.route('/botchallenge/<uuid>')
@limiter.limit("20 per 1 minutes")
def bot_challenge_result(uuid):
    challenge = BotChallenge.query.filter(BotChallenge.uuid == uuid).first()
    if challenge:
        if challenge.is_a_bot is True:
            return render_template('generic_message.html', title=_('Sorry'),
                                   message=_("You took too long to respond so your account has been flagged as a bot."))
        else:
            challenge.is_a_bot = False
            db.session.commit()
            return render_template('generic_message.html', title=_('Thanks!'),
                                   message=_("You have confirmed that your account is operated by a human."))
    else:
        abort(404)


@bp.route('/my-year-in-review/<year>')
@login_required
def my_year_in_review(year):
    return render_template('generic_message.html', title=_('This page is intentionally left blank.'), message=_("We don't track you, so there's not much data to make graphs of."))


@bp.route('/webhook', methods=['POST'])
@limiter.limit("60 per 1 minutes", methods=['POST'])
def receive_webhook():
    # The plugins act on whatever arrives here, so only a caller holding WEBHOOK_SECRET may reach them
    secret = current_app.config['WEBHOOK_SECRET']
    if not secret:
        abort(404)
    if not hmac.compare_digest(request.headers.get('X-Webhook-Secret', '').encode(), secret.encode()):
        abort(403)

    payload = request.get_json()

    if not payload:
        return jsonify({"error": "no payload received"}), 400

    plugins.fire_hook("webhook", payload)

    return '', 202


@bp.route('/health', methods=['HEAD', 'GET'])
def health():
    return 'Ok'


@bp.route('/health2', methods=['GET', 'HEAD'])
def health2():
    # Do some DB access to provide a picture of the performance of the instance
    # This is all busy-work to give an indication to the caller of the instance performance so there is a lot of # noqa comments to silence ruff.

    search_param = request.args.get('search', '')
    # D1312, the same three reads as :289 -- and this endpoint takes no login.
    topic_id = request.args.get('topic_id', 0, type=int)
    feed_id = request.args.get('feed_id', 0, type=int)
    language_id = request.args.get('language_id', 0, type=int)
    nsfw = request.args.get('nsfw', None)
    sort_by = request.args.get('sort_by', 'post_reply_count desc')

    if not g.site.enable_nsfw:
        nsfw = None
    else:
        if nsfw is None:
            nsfw = 'all'

    if request.args.get('prompt'):
        flash(_('You did not choose any topics. Would you like to choose individual communities instead?'))

    _topics = Topic.query.order_by(Topic.name).all()   # busy-work: the queries run, their rows are not used
    _languages = Language.query.order_by(Language.name).all()
    communities = Community.query.filter_by(banned=False)
    if search_param == '':
        pass
    else:
        communities = communities.filter(
            or_(Community.title.ilike(f"%{search_param}%"), Community.ap_id.ilike(f"%{search_param}%")))

    if topic_id != 0:
        communities = communities.filter_by(topic_id=topic_id)

    if language_id != 0:
        communities = communities.join(community_language).filter(community_language.c.language_id == language_id)

    # find all the feeds marked as public
    _public_feeds = Feed.query.filter_by(public=True).filter(listed_feeds_clause(feed_view_domain())).order_by(
        Feed.title).all()

    # if filtering by public feed
    # get all the ids of the communities
    # then filter the communites to ones whose ids match the feed
    if feed_id != 0:
        # D1394, as list_communities:411. This endpoint discards its rows, so
        # there is nothing to read out of it -- but it takes the same parameter
        # from the same untrusted place, and the two bodies are meant to be the
        # same work.
        feed_community_ids = []
        if feed_readable_by(db.session.get(Feed, feed_id), current_user.id if current_user.is_authenticated else None):
            for item in FeedItem.query.filter_by(feed_id=feed_id).all():
                feed_community_ids.append(item.community_id)
        communities = communities.filter(Community.id.in_(feed_community_ids))

    if current_user.is_authenticated:
        if current_user.hide_low_quality:
            communities = communities.filter(Community.low_quality == False)
        banned_from = communities_banned_from(current_user.id)
        if banned_from:
            communities = communities.filter(Community.id.not_in(banned_from))
        if current_user.hide_nsfw == 1:
            nsfw = None
            communities = communities.filter(Community.nsfw == False)
        else:
            if nsfw == 'no':
                communities = communities.filter(Community.nsfw == False)
            elif nsfw == 'yes':
                communities = communities.filter(Community.nsfw == True)
        if current_user.hide_nsfl == 1:
            communities = communities.filter(Community.nsfl == False)
        instance_ids = blocked_or_banned_instances(current_user.id)
        if instance_ids:
            communities = communities.filter(
                or_(Community.instance_id.not_in(instance_ids), Community.instance_id == None))
        filtered_out_community_ids = filtered_out_communities(current_user)
        if len(filtered_out_community_ids):
            communities = communities.filter(Community.id.not_in(filtered_out_community_ids))

    else:
        communities = communities.filter(Community.nsfl == False)
        if nsfw == 'no':
            communities = communities.filter(and_(Community.nsfw == False))
        elif nsfw == 'yes':
            communities = communities.filter(and_(Community.nsfw == True))

    communities = communities.order_by(safe_order_by(sort_by, Community,
                                                     {'title', 'subscriptions_count', 'post_count', 'post_reply_count',
                                                      'last_active', 'created_at'})).limit(100)

    _rows = communities.all()

    return ''
