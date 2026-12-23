import calendar
import csv
import json as python_json
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from io import BytesIO

from flask import redirect, url_for, flash, request, make_response, session, current_app, abort, json, g, send_file, \
    jsonify
from flask_babel import _, lazy_gettext as _l
from flask_login import logout_user, current_user
from markupsafe import Markup
from sqlalchemy import desc, or_, text, asc

from app.extensions import db, cache, celery
from app.connections.bluesky_hosted import profile_changed as bluesky_profile_changed
from app.profiles import style_of, with_style
from app.shared.tasks.people import federate_profile
from app.payments.core import end_subscriptions_of
from app.branding import current_branding
from app.activitypub.signature import default_context, send_post_request
from app.activitypub.util import find_actor_or_create
from app.activitypub.objects import extract_domain_and_actor
# The module, not the name: app.auth.util reaches this file through
# app.activitypub.util before random_token is defined (import cycle: auth.util)
import app.auth.util as auth_util
from app.community.util import search_for_community
from app.community.backfill import retrieve_mods_and_backfill
from app.instance.util import mastodon_csv_handles
from app.user.profile_images import remove_avatar_of, remove_cover_of, replace_avatar, replace_cover
from app.profile_search import listed_here
from app.user.profile_text import set_indexable
from app.constants import *
from app.email import send_verification_email
from app.federation_urls import activity_id, domain_site_name, owner_base
from app.ldap_utils import sync_user_to_ldap
from app.feed_domains import feeds_shown_here_clause
from app.reading import READING_STYLES
from app.local_only import accounts_shown_here_sql, actor_hidden_from, hidden_here, local_only_visible_rss, refuses_remote_contact, \
    remote_contact_refusal_message, user_local_only, without_local_only, without_local_only_actors
from app.visibility import OPEN_VISIBILITIES, visible_to_clause
from app.log_scrub import log_ldap_sync_failure
from app.onion import has_real_ip, is_onion_request
from app.onion_store import onion_store_needed, request_redis
from app.models import Post, Community, CommunityMember, Tag, User, PostReply, Notification, utcnow, File, Site, \
    Instance, Report, UserBlock, CommunityJoinRequest, CommunityBlock, Filter, Domain, DomainBlock, \
    InstanceBlock, NotificationSubscription, PostBookmark, PostReplyBookmark, read_posts, Topic, UserNote, \
    UserExtraField, Feed, FeedMember, user_file, UserFollower, BotChallenge, votes_cast_today, \
    CommunityFlair, CommunityFlairBlock
from app.shared.account_state import warnings_of
from app.shared.site import block_remote_instance
from app.shared.upload import is_refused_upload, process_file_delete, process_upload
# The module, not the names: app.shared.user reaches this file through a blueprint
# package before they are defined (import cycle: app.shared.user)
import app.shared.user as shared_user
from app.shared import featured
import app.profile_privacy as profile_privacy
import app.reads.users as reads_users
from app.user import bp
from app.user.forms import ProfileForm, SettingsForm, DeleteAccountForm, ReportUserForm, \
    FilterForm, KeywordFilterEditForm, RemoteFollowForm, ImportExportForm, UserNoteForm, BanUserForm, DeleteFileForm, \
    UploadFileForm, BlockUserForm, BlockCommunityForm, BlockDomainForm, BlockInstanceForm, UnsubAllForm, \
    AccountAliasForm, RemoveAccountAliasForm
from app.user.utils import unsubscribe_from_community, search_for_user, _get_user_moderates, \
    _get_user_upvoted_posts, _get_user_subscribed_communities, _get_user_posts, _get_user_post_replies, \
    _get_user_archived_replies, _get_user_posts_and_replies, _get_user_same_ip, insert_or_update_user_note, \
    _get_user_same_name, user_for_actor
from app.ui_actions import fragment_or_back, to_user
from app.page_meta import page_description, profile_context
from app.utils import recipients_for
from app.utils import instance_allowed, instance_banned, actor_contains_blocked_words
from app.storefront import is_hosted_server
from urllib.parse import urlsplit
from app.utils import etag_stamp, feed_open_to_clause, quoted_etag
from app.utils import render_template, markdown_to_html, user_access, markdown_to_text, shorten_string, back, user_banned_from_community, \
    gibberish, community_membership, user_filters_home, \
    user_filters_posts, user_filters_replies, theme_choices, \
    blocked_users, add_to_modlog, \
    blocked_communities, piefed_markdown_to_lemmy_markdown, \
    read_language_choices, request_etag_matches, return_304, notif_id_to_string, \
    login_required_if_private_instance, login_required_if_private_instance_unless, recently_upvoted_posts, recently_downvoted_posts, recently_upvoted_post_replies, \
    recently_downvoted_post_replies, reported_posts, user_notes, login_required, get_setting, filtered_out_communities, \
    moderating_communities_ids, blocked_or_banned_instances, blocked_domains, get_task_session, \
    patch_db_session, user_in_restricted_country, referrer, user_pronouns, \
    permission_required, check_anoobis, sql_file, calculate_rss_cache_timeout, safe_redirect_target, show_ban_message, refuse_if_private_instance, as_rss_reader
from app.rss_extras import RSSFeed
import app.api.alpha.views as alpha_views
from app.utils import user_filters_languages
from app.hidden_routes import hidden_notifications, notification_hidden, off_this_host, path_hidden_here, unread_shown
from app.local_names import local_clause, local_named, named_by_actor, notification_href
from app.storefront import current_storefront, domain_for_host, hosted_instance_ids, is_local_host, path_name, storefront_query_cache_key, \
    storefront_url
from app.utils import ap_alternate_url
from app import ui
from app.utils import canonical_host
import app.extensions as app_pkg
from app.form_choices import select_choices

from app.permissions import ban_refusal, holds_any_grant, may_act_on_user, may_ban, unban_refusal
# D1042. A settings export is a few kilobytes; this is two orders of magnitude
# above the largest real one, and the application sets no MAX_CONTENT_LENGTH of
# its own, so without a limit here the upload size is whatever the client sends.
SETTINGS_IMPORT_MAX_BYTES = 5 * 1024 * 1024

# D1062. The URL box holds 10,000 characters, which is roughly a thousand
# lines, and each line became a File row exempt from the storage quota.
FILE_URLS_PER_UPLOAD = 25


def settings_import_contents(contents):
    """The stored settings upload as a dict, or {} -- nothing to import -- when it is not a JSON object.

    The upload is checked for a .json extension and nothing else, so its bytes are an input like its entries: not
    JSON, not UTF-8, nested past the decoder's stack, or a list or string at the top all used to raise out of the
    task. None is a Redis key that expired before the worker ran.
    """
    if contents is None:
        return {}
    try:
        contents_json = json.loads(contents)
    except (ValueError, RecursionError):
        return {}
    return contents_json if isinstance(contents_json, dict) else {}


def import_entries(contents_json, key):
    """The entries under `key`, refused unless they are a list and capped, keeping only entries of the shape the task
    uses them as.

    A string passed where a list belongs iterates its CHARACTERS: measured as
    `PROBE v4 find_actor_or_create calls: 25 first arg: h` for a single URL
    given as a bare string. The file is user-supplied, so its shape is an
    input to validate rather than an assumption -- and so is each entry's: a
    number given to find_actor_or_create raised AttributeError, a user note
    that was not an object with a string target and body raised TypeError or
    KeyError, and any of them failed the whole task.
    """
    entries = contents_json.get(key)
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries[:IMPORT_MAX_ENTRIES] if _is_import_entry(key, entry)]


def _is_import_entry(key, entry):
    """A user note is an object with a string target and text (import_note_text); every other entry is a string."""
    if key == 'user_notes':
        return (isinstance(entry, dict) and isinstance(entry.get('target'), str)
                and isinstance(import_note_text(entry), str))
    return isinstance(entry, str)


def import_note_text(entry: dict):
    """A user note entry's text: under 'note', which is what export_user_settings writes, else under 'body', which
    is what this import used to read -- so an export imports again and a file written for the old import still
    does. 'note' wins whenever it is present, string or not, as text_color wins over textColor on a flair."""
    return entry['note'] if 'note' in entry else entry.get('body')


@bp.route('/people', methods=['GET', 'POST'])
@login_required
def show_people():
    return redirect(url_for('instance.instance_people', instance_domain=current_app.config['SERVER_NAME']))


@bp.route('/user/<int:user_id>', methods=['GET'])
@login_required_if_private_instance
def show_profile_by_id(user_id):
    user = db.session.get(User, user_id) or abort(404)
    return show_profile(user)


@login_required_if_private_instance_unless(listed_here)   # a member who lists their profile in search shows it to all
@check_anoobis
def show_profile(user):
    if (user.deleted or user.banned) and current_user.is_anonymous:
        abort(404)
    if hidden_here(user):
        abort(404)   # a logged-out visitor never sees a local-only account (owner ruling 2026-10-21)

    if user.deleted:
        flash(_('This user has been deleted.'), 'warning')
    elif user.banned:
        flash(_('This user has been banned.'), 'warning')

    post_page = request.args.get('post_page', 1, type=int)
    replies_page = request.args.get('replies_page', 1, type=int)
    overview_page = request.args.get('overview_page', 1, type=int)

    # posts and replies
    moderates = _get_user_moderates(user)
    subscribed = _get_user_subscribed_communities(user)
    posts = _get_user_posts(user, post_page)
    post_replies = _get_user_post_replies(user, replies_page)
    archived_post_replies = _get_user_archived_replies(user)
    overview_items, overview_has_next_page = _get_user_posts_and_replies(user, overview_page)
    same_ip_address = _get_user_same_ip(user)
    same_user_name = _get_user_same_name(user)

    # profile info
    canonical = user.ap_public_url if user.ap_public_url else None
    description = page_description(markdown_to_text(user.about) if user.about else '', profile_context(user.display_name()))

    # find all user feeds marked as public
    user_has_public_feeds = False
    user_public_feeds = Feed.query.filter_by(public=True).filter_by(user_id=user.id).filter(
        feeds_shown_here_clause()).all()   # never one hidden here (task 7)

    if len(user_public_feeds) > 0:
        user_has_public_feeds = True

    following = User.query.filter(User.banned == False).join(UserFollower, UserFollower.remote_user_id == User.id).\
        filter(UserFollower.local_user_id == user.id, UserFollower.is_inward == False, UserFollower.is_accepted == True).all()
    followers = User.query.filter(User.banned == False).join(UserFollower, UserFollower.remote_user_id == User.id). \
        filter(UserFollower.local_user_id == user.id, UserFollower.is_inward == True, UserFollower.is_accepted == True).all()
    # what the person discloses of their followers, and how many posts and comments the viewer is told of
    # (spec 2026-11-26-profile-privacy)
    viewer_id = current_user.get_id()
    followers_shown = profile_privacy.followers_shown(user, viewer_id)
    followers_count = len(followers) if followers_shown == profile_privacy.FOLLOWERS_COUNT else None
    if followers_shown != profile_privacy.FOLLOWERS_LIST:
        followers = []
    shows_comments = profile_privacy.shows_comments(user, viewer_id)
    if profile_privacy.shows_community_posts(user, viewer_id) and shows_comments:
        profile_post_count, profile_comment_count = user.post_count, user.post_reply_count
    else:
        profile_post_count, profile_comment_count = reads_users.listable_counts([user], viewer_id)[user.id]

    bot_challenge = BotChallenge.query.filter(BotChallenge.user_id == user.id).first()

    # R7: what the person features, and whether the reader features them
    featured_tags = [db.session.get(Tag, row.tag_id) for row in featured.featured_tags_of(user.id)]
    endorsed_people = featured.endorsed_people(user)
    reader_endorses = current_user.is_authenticated and featured.endorsed(current_user.id, user.id)
    if profile_privacy.members_only_outsider(viewer_id):
        # a listed profile on a members-only domain, signed out: none of the other members it would name chose to be
        # public (app.profile_privacy); comments and the followers list are already left out
        moderates, subscribed, following, endorsed_people, archived_post_replies = [], [], [], [], []

    # pagination urls
    post_next_url = url_for('activitypub.user_profile', actor=user.link(),
                            post_page=posts.next_num) if posts.has_next else None
    post_prev_url = url_for('activitypub.user_profile', actor=user.link(),
                            post_page=posts.prev_num) if posts.has_prev and post_page != 1 else None
    replies_next_url = url_for('activitypub.user_profile',
                               actor=user.link(),
                               replies_page=post_replies.next_num) if post_replies.has_next else None
    replies_prev_url = url_for('activitypub.user_profile',
                               actor=user.link(),
                               replies_page=post_replies.prev_num) if post_replies.has_prev and replies_page != 1 else None
    overview_next_url = url_for('activitypub.user_profile',
                                actor=user.link(),
                                overview_page=overview_page + 1) if overview_has_next_page else None
    overview_prev_url = url_for('activitypub.user_profile',
                                actor=user.link(),
                                overview_page=overview_page - 1) if overview_page != 1 else None
    posting_pattern_labels = []
    posting_pattern_values = []
    comment_pattern_labels = []
    comment_pattern_values = []
    voting_pattern_labels = []
    voting_pattern_values = []
    if current_user.is_authenticated:
        vote_quota_used = votes_cast_today(user.id, needed=False) / current_app.config['VOTE_QUOTA']   # shown only

        # Generate graph of which hours of the day the user posts at. Bots tend to have a distinctive look.
        sql = """select
                    h.hour_of_day,
                    count(p.id) as post_count
                from generate_series(0, 23) as h(hour_of_day)
                left join post p
                    on extract(hour from p.created_at) = h.hour_of_day
                    and p.created_at >= now() - interval '1 month'
                    and p.user_id = :user_id
                group by h.hour_of_day
                order by h.hour_of_day;"""
        posting_pattern = db.session.execute(text(sql), {'user_id': user.id}).all()
        posting_pattern_labels = [x for x, y in posting_pattern]
        posting_pattern_values = [y for x, y in posting_pattern]

        sql = """select
                            h.hour_of_day,
                            count(p.id) as post_count
                        from generate_series(0, 23) as h(hour_of_day)
                        left join post_reply p
                            on extract(hour from p.created_at) = h.hour_of_day
                            and p.created_at >= now() - interval '1 month'
                            and p.user_id = :user_id
                        group by h.hour_of_day
                        order by h.hour_of_day;"""
        comment_pattern = db.session.execute(text(sql), {'user_id': user.id}).all()
        comment_pattern_labels = [x for x, y in comment_pattern]
        comment_pattern_values = [y for x, y in comment_pattern]

        # Generate graph of which hours of the day the user votes at. Bots tend to have a distinctive look.
        sql = """select
                    h.hour_of_day,
                    count(v.id) as vote_count
                from generate_series(0, 23) as h(hour_of_day)
                left join (
                    select id, user_id, author_id, created_at from post_vote
                    union all
                    select id, user_id, author_id, created_at from post_reply_vote
                ) v
                    on extract(hour from v.created_at) = h.hour_of_day
                    and v.created_at >= now() - interval '30 days'
                    and v.author_id != v.user_id
                    and v.user_id = :user_id
                group by h.hour_of_day
                order by h.hour_of_day;"""
        # this account's votes alone: v1.9.3 matched user_name, which every account of that name on any server
        # or any of our domains shares
        voting_pattern = db.session.execute(text(sql), {'user_id': user.id}).all()
        voting_pattern_labels = [x for x, y in voting_pattern]
        voting_pattern_values = [y for x, y in voting_pattern]
    else:
        vote_quota_used = 0

    ap_alternate = None if user_local_only(user) else ap_alternate_url(user)   # 404 to every other server
    response = make_response(render_template('user/show_profile.html', user=user, posts=posts, post_replies=post_replies,
                           moderates=moderates, canonical=canonical, title=_('Posts by %(user_name)s',
                                                                             user_name=user.user_name),
                           description=description, subscribed=subscribed, disable_voting=True,
                           user_notes=user_notes(current_user.get_id()), posting_pattern_labels=posting_pattern_labels,
                           posting_pattern_values=posting_pattern_values, comment_pattern_labels=comment_pattern_labels,
                           comment_pattern_values=comment_pattern_values, voting_pattern_labels=voting_pattern_labels,
                           voting_pattern_values=voting_pattern_values, show_posts_tab=request.args.get('show_posts_tab'),
                           post_next_url=post_next_url, post_prev_url=post_prev_url,
                           replies_next_url=replies_next_url, replies_prev_url=replies_prev_url,
                           noindex=not user.indexable, show_post_community=True, hide_vote_buttons=True,
                           show_deleted=user_access('view user details', current_user.get_id(), on=user),
                           reported_posts=reported_posts(current_user.get_id()),
                           moderated_community_ids=moderating_communities_ids(current_user.get_id()),
                           rss_feed=f"{storefront_url()}/u/{user.link()}/feed" if user.post_count > 0 else None,
                           rss_feed_name=f"{user.display_name()} on {current_branding().name}" if user.post_count > 0 else None,
                           user_has_public_feeds=user_has_public_feeds, user_public_feeds=user_public_feeds,
                           overview_items=overview_items, overview_next_url=overview_next_url,
                           overview_prev_url=overview_prev_url, same_ip_address=same_ip_address,
                           same_user_name=same_user_name,
                           archived_post_replies=archived_post_replies,
                           followers=followers, following=following, followers_count=followers_count,
                           profile_post_count=profile_post_count, profile_comment_count=profile_comment_count,
                           shows_comments=shows_comments,
                           bot_challenge=bot_challenge, vote_quota_used=vote_quota_used,
                           featured_tags=featured_tags, endorsed_people=endorsed_people,
                           reader_endorses=reader_endorses,
                           ap_alternate=ap_alternate))
    # C1 item 1: the profile advertises its ActivityPub id as the post page does (D1086). `add`, not `set`: the
    # preload Link render_template wrote must survive.
    if ap_alternate:
        response.headers.add('Link', f'<{ap_alternate}>; rel="alternate"; type="application/activity+json"')
    response.vary.add('Accept')
    return response


@bp.route('/u/<actor>/upvotes')
@login_required_if_private_instance
def user_upvotes(actor):
    actor = actor.strip()
    user = user_for_actor(actor)

    # D1074. `_get_user_upvoted_posts` reads `user.id`, and it was called
    # BEFORE the `if user is not None` check three lines below -- so an actor
    # this instance cannot resolve was `AttributeError: 'NoneType' object has
    # no attribute 'id'` rather than the 404 the function goes on to produce.
    # D992's shape; the guard exists, it was just in the wrong place.
    if user is None or hidden_here(user):
        abort(404)   # as the profile: a logged-out visitor never sees a local-only account

    upvoted = _get_user_upvoted_posts(user)

    if user is not None:
        return render_template('user/show_upvoted.html', user=user,
                               title=_('Posts upvoted by %(user_name)s', user_name=user.user_name),
                               upvoted=upvoted, disable_voting=True,
                               user_notes=user_notes(current_user.get_id()),
                               rss_feed=f"{storefront_url()}/u/{user.link()}/feed" if user.post_count > 0 else None,
                               rss_feed_name=f"{user.display_name()} on {current_branding().name}" if user.post_count > 0 else None)


def admin_viewed_user(actor) -> User:
    """The account an admin's view of one names: found as its profile finds it, a banned one too (an admin looks
    at those), and 404 for a name nobody holds or an account hidden here -- no clearnet viewer, admins included, sees
    an onion account (follow-up F6)."""
    user = user_for_actor(actor, allow_banned=True)
    if user is None or hidden_here(user):
        abort(404)
    return user


@bp.route('/u/<actor>/voting_patterns')
@login_required_if_private_instance
@permission_required('manage users')
def user_voting_patterns(actor):
    user = admin_viewed_user(actor)

    votes_received_sql = accounts_shown_here_sql(sql_file('user_votes_received'))

    votes_cast_sql = accounts_shown_here_sql(sql_file('user_votes_cast'))

    votes_received = db.session.execute(text(votes_received_sql), {'user_id': user.id, 'top_n': 12, 'days': 60}).all()

    votes_cast = db.session.execute(text(votes_cast_sql), {'user_id': user.id, 'top_n': 12, 'days': 60}).all()

    return render_template('user/voting_patterns.html', user=user,
                           title=_('Voting patterns of %(user_name)s', user_name=user.user_name),
                           votes_received=votes_received, votes_cast=votes_cast
                           )


@bp.route('/u/<actor>/voting_patterns_down')
@login_required_if_private_instance
@permission_required('manage users')
def user_voting_patterns_down(actor):
    user = admin_viewed_user(actor)

    downvote_sql = """
        select author_id, created_at, effect, 'post' as kind, post_id as item_id
        from "post_vote" where user_id = :user_id and effect < 0
        union all
        select author_id, created_at, effect, 'comment' as kind, post_reply_id as item_id
        from "post_reply_vote" where user_id = :user_id and effect < 0
        order by created_at desc """
    votes_cast = db.session.execute(text(downvote_sql), {'user_id': user.id}).all()

    author_ids = {vote.author_id for vote in votes_cast if vote.author_id}
    authors = {author.id: author for author in User.query.filter(User.id.in_(author_ids)).all()} if author_ids else {}
    hidden = {author_id for author_id, author in authors.items() if hidden_here(author)}   # follow-up F6
    if hidden:
        votes_cast = [vote for vote in votes_cast if vote.author_id not in hidden]
        authors = {author_id: author for author_id, author in authors.items() if author_id not in hidden}

    return render_template('user/voting_patterns_down.html', user=user,
                           title=_('Downvoting history of %(user_name)s', user_name=user.user_name),
                           votes=votes_cast, authors=authors
                           )


@bp.route('/u/<actor>/post_timing')
@login_required_if_private_instance
@permission_required('manage users')
def user_post_timing(actor):
    user = admin_viewed_user(actor)

    posts = Post.query.filter(Post.user_id == user.id).order_by(desc(Post.posted_at)).limit(100).all()

    # posts made within 60 seconds of the post before or after them
    close_together = set()
    for newer, older in zip(posts, posts[1:]):
        if (newer.posted_at - older.posted_at).total_seconds() < 46:
            close_together.add(newer.id)
            close_together.add(older.id)

    return render_template('user/post_timing.html', user=user,
                           title=_('Post timings of %(user_name)s', user_name=user.user_name),
                           posts=posts, close_together=close_together
                           )


@bp.route('/u/<actor>/profile', methods=['GET', 'POST'])
@login_required
def edit_profile(actor):
    actor = actor.strip()
    user = User.query.filter(local_clause(User, actor), User.deleted.is_(False), User.banned.is_(False)).first()
    if user is None:
        abort(404)
    if current_user.id != user.id:
        abort(401)
    delete_form = DeleteAccountForm()
    unsub_form = UnsubAllForm()
    form = ProfileForm()
    old_email = user.email
    if form.validate_on_submit() and not current_user.banned:
        current_user.title = form.title.data.strip()
        current_user.email = form.email.data.strip()
        # Email address has changed - request verification of new address
        if form.email.data.strip() != old_email and get_setting('email_verification', True):
            current_user.verified = False
            verification_token = auth_util.random_token(16)
            current_user.verification_token = verification_token
            send_verification_email(current_user)
            flash(_('You have changed your email address so we need to verify it. Please check your email inbox for a verification link.'),
                  'warning')
        current_user.email = form.email.data.strip()
        password_updated = False
        if form.password.data.strip() != '':
            # set_password() stamps password_updated_at itself, so that every
            # password change revokes API tokens and not just this one.
            current_user.set_password(form.password.data)
            password_updated = True
        current_user.about = piefed_markdown_to_lemmy_markdown(form.about.data, owner_base(current_user))   # C3
        current_user.about_html = markdown_to_html(form.about.data, link_base=owner_base(current_user))
        current_user.matrix_user_id = form.matrixuserid.data
        current_user.extra_fields = []
        current_user.timezone = form.timezone.data
        for number in range(1, 5):   # in the form's order, which is the profile's (modern UI P4)
            label, text = getattr(form, f'extra_label_{number}').data.strip(), getattr(form, f'extra_text_{number}').data.strip()
            if label and text:
                current_user.extra_fields.append(UserExtraField(label=label, text=text, position=number))
        if 'profile_layout' in request.form:   # the modern edit page's look; the classic page sends none of it (P4)
            with_style(current_user, layout=form.profile_layout.data, avatar_shape=form.avatar_shape.data,
                       avatar_focus=[form.avatar_focus_x.data if form.avatar_focus_x.data is not None else 50,
                                     form.avatar_focus_y.data if form.avatar_focus_y.data is not None else 50],
                       banner_focus=[form.banner_focus_x.data if form.banner_focus_x.data is not None else 50,
                                     form.banner_focus_y.data if form.banner_focus_y.data is not None else 50],
                       banner_alt=form.banner_alt.data or '')
        current_user.bot = form.bot.data
        current_user.reposter = form.reposter.data
        db.session.commit()

        # D1047. `request.files['...']` raises `BadRequestKeyError` -- a 400 --
        # for a submission that does not carry the field. The browser form
        # always does, so this was a 400 for every other client, and the same
        # shape as D1003's `.data.strip()` on an unsubmitted field. `.get()`
        # answers None, which the `if` below already handles.
        profile_file = request.files.get('profile_file')
        if profile_file and profile_file.filename != '':
            replace_avatar(current_user, profile_file)   # the old one goes once the new one is in

        banner_file = request.files.get('banner_file')
        if banner_file and banner_file.filename != '':
            replace_cover(current_user, banner_file)
        bluesky_profile_changed(current_user)   # a Bluesky account made here shows the same profile (ATProto §6)
        federate_profile(current_user)   # and so do the fediverse servers following them (modern UI P4)

        # Sync to LDAP
        try:
            sync_user_to_ldap(
                current_user.user_name,
                current_user.email,
                form.password.data.strip() if password_updated else None
            )
        except Exception as e:
            # Log error but don't fail the profile update
            log_ldap_sync_failure(current_user.user_name, e)

        cache.delete_memoized(user_pronouns)
        cache.delete_memoized(alpha_views.user_view)
        flash(_('Your changes have been saved.'), 'success')

        return redirect(url_for('user.edit_profile', actor=actor))
    elif request.method == 'GET':
        form.title.data = current_user.title
        form.email.data = current_user.email
        form.about.data = current_user.about
        form.timezone.data = current_user.timezone
        i = 1
        for extra_field in current_user.extra_fields:
            getattr(form, f"extra_label_{i}").data = extra_field.label
            getattr(form, f"extra_text_{i}").data = extra_field.text
            i += 1
        form.matrixuserid.data = current_user.matrix_user_id
        style = style_of(current_user)
        form.profile_layout.data, form.avatar_shape.data = style['layout'], style['avatar_shape']
        (form.avatar_focus_x.data, form.avatar_focus_y.data), (form.banner_focus_x.data, form.banner_focus_y.data) = \
            style['avatar_focus'], style['banner_focus']
        form.banner_alt.data = style['banner_alt']
        form.bot.data = current_user.bot
        form.reposter.data = current_user.reposter
        form.password.data = ''

    return render_template('user/edit_profile.html', title=_('Edit profile'), form=form, user=current_user,
                           markdown_editor=current_user.markdown_editor, delete_form=delete_form, unsub_form=unsub_form)


# D1041. POST-only, two of D988's eleven. A forged GET deleted the viewer's
# own avatar -- small harm, but the same shape as D955 and free to close now
# that this blueprint has a slice. The nested `if current_user.avatar_id:`
# could not be false and is gone with it, as in `remove_icon` (D983).
@bp.route('/user/remove_avatar', methods=['POST'])
@fragment_or_back('/user/settings')   # modern UI P1: a plain form POST goes back to the page
@login_required
def remove_avatar():
    remove_avatar_of(current_user)
    return _('Avatar removed!')


# D1041's second site.
@bp.route('/user/remove_cover', methods=['POST'])
@fragment_or_back('/user/settings')   # modern UI P1: a plain form POST goes back to the page
@login_required
def remove_cover():
    remove_cover_of(current_user)
    return '<div> ' + _('Banner removed!') + '</div>'


# export settings function. used in the /user/settings for a user to export their own settings
def export_user_settings(user):
    # make the empty dict
    user_dict = {}

    # take the current_user already found
    # add user's settings to the dict for output
    # arranged to match the lemmy settings output order
    user_dict['display_name'] = user.title
    user_dict['bio'] = user.about
    if user.avatar_image() != '':
        user_dict['avatar'] = f"{current_app.config['SERVER_URL']}/{user.avatar_image()}"
    if user.cover_image() != '':
        user_dict['banner'] = f"{current_app.config['SERVER_URL']}/{user.cover_image()}"
    user_dict['matrix_id'] = user.matrix_user_id
    user_dict['bot_account'] = user.bot
    if user.hide_nsfw == 1:
        lemmy_show_nsfw = False
    else:
        lemmy_show_nsfw = True
    if user.ignore_bots == 1:
        lemmy_show_bot_accounts = False
    else:
        lemmy_show_bot_accounts = True
    user_dict['settings'] = {
        "email": f"{user.email}",
        "show_nsfw": lemmy_show_nsfw,
        "theme": user.theme,
        "default_sort_type": f'{user.default_sort}'.capitalize(),
        "default_listing_type": f'{user.default_filter}'.capitalize(),
        "interface_language": user.interface_language,
        "show_bot_accounts": lemmy_show_bot_accounts,
        # the below items are needed for lemmy to do the import
        # the "id" and "person_id" are just set to 42
        # as they expect an int, but it does not override the
        # existing user's "id"  and "public_id"
        "id": 42,
        "person_id": 42,
        "show_avatars": True,
        "send_notifications_to_email": False,
        "show_scores": True,
        "show_read_posts": True,
        "email_verified": False,
        "accepted_application": True,
        "open_links_in_new_tab": False,
        "blur_nsfw": True,
        "auto_expand": False,
        "infinite_scroll_enabled": False,
        "admin": False,
        "post_listing_mode": "List",
        "totp_2fa_enabled": False,
        "enable_keyboard_navigation": False,
        "enable_animated_images": True,
        "collapse_bot_comments": False

    }
    # get the user subscribed communities' ap_profile_id
    user_subscribed_communities = []
    for c in user.communities():
        if c.ap_profile_id is None:
            continue
        else:
            user_subscribed_communities.append(c.ap_profile_id)
    user_dict['followed_communities'] = user_subscribed_communities

    # the people this account follows, or has asked to (a refused follow is not one), as their actor URLs
    followed = db.session.query(User).join(UserFollower, UserFollower.remote_user_id == User.id).filter(
        UserFollower.local_user_id == user.id, UserFollower.is_inward == False,
        UserFollower.is_accepted.is_not(False), User.deleted == False).order_by(UserFollower.id)
    user_dict['followed_users'] = [followed_user.profile_id() for followed_user in followed]

    # get bookmarked/saved posts
    bookmarked_posts = []
    post_bookmarks = PostBookmark.query.filter_by(user_id=user.id).all()
    for pb in post_bookmarks:
        p = Post.query.filter_by(id=pb.post_id).first()
        bookmarked_posts.append(p.ap_id)
    user_dict['saved_posts'] = bookmarked_posts

    # get bookmarked/saved comments
    saved_comments = []
    post_reply_bookmarks = PostReplyBookmark.query.filter_by(user_id=user.id).all()
    for prb in post_reply_bookmarks:
        pr = PostReply.query.filter_by(id=prb.post_reply_id).first()
        saved_comments.append(pr.ap_id)
    user_dict['saved_comments'] = saved_comments

    # get blocked communities
    blocked_communities = []
    community_blocks = CommunityBlock.query.filter_by(user_id=user.id).all()
    for cb in community_blocks:
        c = Community.query.filter_by(id=cb.community_id).first()
        blocked_communities.append(c.ap_public_url)
    user_dict['blocked_communities'] = blocked_communities

    # get blocked users
    blocked_users = []
    user_blocks = UserBlock.query.filter_by(blocker_id=user.id).all()
    for ub in user_blocks:
        blocked_user = User.query.filter_by(id=ub.blocked_id).first()
        blocked_users.append(blocked_user.ap_public_url)
    user_dict['blocked_users'] = blocked_users

    # get blocked instances
    blocked_instances = []
    instance_blocks = InstanceBlock.query.filter_by(user_id=user.id).all()
    for ib in instance_blocks:
        i = Instance.query.filter_by(id=ib.instance_id).first()
        blocked_instances.append(i.domain)
    user_dict['blocked_instances'] = blocked_instances

    notes = []
    for user_note in UserNote.query.filter(UserNote.user_id == user.id):
        target = db.session.get(User, user_note.target_id)
        if target:  # pragma: no cover
            # Unreachable while `user_note_target_id_fkey` holds: the row
            # cannot name a user that does not exist, and a deleted account
            # keeps its row. Kept as defence against that key being relaxed,
            # and marked rather than covered -- the only way to reach the false
            # arm from a test is to patch `db.session.get`, which also breaks
            # the login the request needs.
            notes.append({'target': target.profile_id(), 'body': user_note.body})
    user_dict['user_notes'] = notes

    # piefed versions of (most of) the same settings
    # TO-DO: adjust the piefed side import method to just take the doubled
    # settings from the lemmy formatted output. Then remove the duplicate
    # items here.
    user_dict['user_name'] = user.user_name
    user_dict['title'] = user.title
    user_dict['email'] = user.email
    user_dict['about'] = user.about
    user_dict['about_html'] = user.about_html
    user_dict['keywords'] = user.keywords
    user_dict['matrix_user_id'] = user.matrix_user_id
    user_dict['hide_nsfw'] = user.hide_nsfw
    user_dict['hide_nsfl'] = user.hide_nsfl
    user_dict['receive_message_mode'] = user.receive_message_mode
    user_dict['bot'] = user.bot
    user_dict['ignore_bots'] = user.ignore_bots
    user_dict['default_sort'] = user.default_sort
    user_dict['default_filter'] = user.default_filter
    user_dict['theme'] = user.theme
    user_dict['markdown_editor'] = user.markdown_editor
    user_dict['interface_language'] = user.interface_language
    user_dict['reply_collapse_threshold'] = user.reply_collapse_threshold
    if user.avatar_image() != '':
        user_dict['avatar_image'] = f"{current_app.config['SERVER_URL']}/{user.avatar_image()}"
    if user.cover_image() != '':
        user_dict['cover_image'] = f"{current_app.config['SERVER_URL']}/{user.cover_image()}"
    user_dict['user_blocks'] = blocked_users

    # setup the BytesIO buffer
    buffer = BytesIO()
    buffer.write(str(python_json.dumps(user_dict)).encode('utf-8'))
    buffer.seek(0)

    # pass the buffer back to the calling function, so it can be given to the
    # user for downloading
    return buffer


@bp.route('/user/warnings')
@login_required
def user_warnings():
    """What admins did to one's own account, and why (app.shared.account_state)."""
    actions = {'none': _('Warning'), 'disable': _('Login disabled'), 'sensitive': _('Posts marked sensitive'),
               'silence': _('Posting limited'), 'suspend': _('Banned')}
    return render_template('user/warnings.html', title=_('Moderation of your account'),
                           warnings=warnings_of(current_user).limit(100).all(), actions=actions)


@bp.route('/user/settings', methods=['GET', 'POST'])
@login_required
def user_settings():
    user = User.query.filter_by(id=current_user.id, deleted=False, banned=False, ap_id=None).first()
    if user is None:
        abort(404)
    form = SettingsForm()
    form.theme.choices = select_choices(theme_choices(current_storefront().id, user.theme))
    form.interface_language.choices = select_choices([
        ('', _l('Auto-detect')),
        ('eu', _l('Basque')),
        ('ca', _l('Catalan')),
        ('ceb', _l('Cebuano')),
        ('zh', _l('Chinese')),
        ('en', _l('English')),
        ('fil', _l('Filipino / Tagalog')),
        ('fi', _l('Finnish')),
        ('fr', _l('French')),
        ('de', _l('German')),
        ('hi', _l('Hindi')),
        ('it', _l('Italian')),
        ('ja', _l('Japanese')),
        ('ko', _l('Korean')),
        ('es', _l('Spanish')),
        ('fa', _l('Persian')),
        ('pl', _l('Polish')),
        ('ru', _l('Russian')),
        ('uk', _l('Ukrainian')),
    ])
    form.read_languages.choices = select_choices(read_language_choices())
    form.ui.choices = ui.ui_choices()
    ui_chosen = False
    if form.validate_on_submit():
        old_read_languages = current_user.read_language_ids
        current_user.newsletter = form.newsletter.data
        current_user.searchable = form.searchable.data
        set_indexable(current_user, form.indexable.data)
        current_user.profile_in_search = form.profile_in_search.data
        current_user.hide_read_posts = form.hide_read_posts.data
        current_user.home_followed_tags = form.home_followed_tags.data
        current_user.default_sort = form.default_sort.data
        current_user.default_comment_sort = form.default_comment_sort.data
        current_user.default_filter = form.default_filter.data
        current_user.theme = form.theme.data
        if 'ui' in request.form and request.form['ui'] in ('', ui.CLASSIC) or \
                (request.form.get('ui') == ui.MODERN and ui.modern_offered()):
            current_user.ui = request.form['ui']   # anything else posted keeps the stored choice
            ui_chosen = True
        current_user.allow_community_themes = form.allow_community_themes.data
        current_user.show_instance_details = form.show_instance_details.data
        current_user.email_unread = form.email_unread.data
        current_user.markdown_editor = form.markdown_editor.data
        current_user.interface_language = form.interface_language.data
        current_user.feed_auto_follow = form.feed_auto_follow.data
        current_user.feed_auto_leave = form.feed_auto_leave.data
        current_user.read_language_ids = form.read_languages.data
        current_user.accept_private_messages = form.accept_private_messages.data
        current_user.font = form.font.data
        current_user.keyboard_shortcuts = form.keyboard_shortcuts.data
        if 'profiles_layout' in request.form and form.profiles_layout.data in ('', 'feed', 'grid', 'media'):
            current_user.profiles_layout = form.profiles_layout.data   # the modern settings page's (P4)
        if 'reading_style' in request.form and form.reading_style.data in READING_STYLES:
            current_user.reading_style = form.reading_style.data   # the modern settings page's (calm reading §8)
        current_user.code_style = form.code_style.data
        current_user.additional_css = form.additional_css.data
        current_user.page_length = form.page_length.data
        session['ui_language'] = form.interface_language.data
        current_user.vote_privately = not form.federate_votes.data
        current_user.microblog_feed = form.microblog_feed.data
        current_user.microblogs_private = form.microblog_privacy.data == 'private'
        current_user.show_subscribed_communities = form.show_subscribed_communities.data
        current_user.profile_community_posts = form.profile_community_posts.data
        current_user.profile_comments = form.profile_comments.data
        current_user.profile_followers = form.profile_followers.data
        current_user.ap_manually_approves_followers = form.manually_approves_followers.data

        if current_user.page_length and current_user.page_length > current_app.config['PAGE_LENGTH']:
            current_user.page_length = current_app.config['PAGE_LENGTH']

        db.session.commit()
        cache.delete_memoized(alpha_views.user_view)

        if old_read_languages != current_user.read_language_ids:
            cache.delete_memoized(user_filters_languages, current_user.id)

        flash(_('Your changes have been saved.'), 'success')

        resp = make_response(redirect(url_for('user.user_settings')))

        # Handle max_hours_per_day changes with restriction logic
        current_max_hours = request.cookies.get('max_hours_per_day', '')
        new_max_hours = form.max_hours_per_day.data
        new_restriction_setting = form.max_hours_change_restriction.data

        resp.set_cookie('max_hours_change_restriction', new_restriction_setting,
                        expires=datetime(year=2099, month=12, day=30))

        # Only handle restriction date logic if max_hours_per_day has actually changed
        if str(new_max_hours) != str(current_max_hours):
            restriction_cookie = request.cookies.get('max_hours_restriction_date')
            current_date = datetime.now()

            # D1051/D1052. Both of these read a COOKIE and parsed it without a
            # guard: `int('abc')` and
            # `datetime.fromisoformat('not-a-date')` are each a ValueError, so a
            # corrupt or crafted cookie was a 500 on the settings page --
            # measured both ways. The cookies are set to expire in 2099, so a
            # single bad value locked the account out of its own settings for
            # good. An unreadable restriction is treated as no restriction,
            # which is the state the cookie describes before it is first set.
            restriction_date = None
            current_hours_limit = 0
            try:
                current_hours_limit = int(current_max_hours) if current_max_hours else 0
            except ValueError:
                current_hours_limit = 0
            if restriction_cookie:
                try:
                    restriction_date = datetime.fromisoformat(restriction_cookie)
                except ValueError:
                    restriction_date = None

            if restriction_date is not None and current_hours_limit > 0:

                # Check if restriction period has passed
                if current_date < restriction_date:
                    # Still restricted, don't allow change
                    flash(_('You cannot change the daily usage limit until %(date)s',
                           date=restriction_date.strftime('%Y-%m-%d %H:%M')), 'warning')
                    # Revert to old value
                    new_max_hours = current_max_hours
                else:
                    # Restriction period has passed, allow change and set new restriction
                    if new_restriction_setting != 'anytime':
                        future_date = _calculate_future_date(new_restriction_setting)
                        resp.set_cookie('max_hours_restriction_date', future_date.isoformat(),
                                        expires=datetime(year=2099, month=12, day=30))
            else:
                # No current restriction or no current limit set, set restriction if needed
                if new_restriction_setting != 'anytime' and new_max_hours and int(new_max_hours) > 0:
                    future_date = _calculate_future_date(new_restriction_setting)
                    resp.set_cookie('max_hours_restriction_date', future_date.isoformat(),
                                    expires=datetime(year=2099, month=12, day=30))

        # Set the max_hours_per_day cookie (either new value or reverted old value)
        if new_max_hours:
            resp.set_cookie('max_hours_per_day', str(new_max_hours), expires=datetime(year=2099, month=12, day=30))
        else:
            resp.set_cookie('max_hours_per_day', '', expires=datetime.min)
            # Clear restriction cookies if no limit is set
            resp.set_cookie('max_hours_restriction_date', '', expires=datetime.min)
            resp.set_cookie('max_hours_change_restriction', '', expires=datetime.min)

        resp.set_cookie('compact_level', form.compaction.data, expires=datetime(year=2099, month=12, day=30))
        resp.set_cookie('low_bandwidth', '1' if form.low_bandwidth_mode.data else '0',
                        expires=datetime(year=2099, month=12, day=30))
        if ui_chosen:
            ui.forget_choice(resp)   # the setting decides from now on, not an earlier switch
        return resp

    elif request.method == 'GET':
        form.newsletter.data = current_user.newsletter
        form.email_unread.data = current_user.email_unread
        form.searchable.data = current_user.searchable
        form.indexable.data = current_user.indexable
        form.profile_in_search.data = current_user.profile_in_search
        form.hide_read_posts.data = current_user.hide_read_posts
        form.home_followed_tags.data = current_user.home_followed_tags
        form.default_sort.data = current_user.default_sort
        form.default_comment_sort.data = current_user.default_comment_sort
        form.default_filter.data = current_user.default_filter
        form.theme.data = current_user.theme
        form.ui.data = current_user.ui
        form.allow_community_themes.data = current_user.allow_community_themes
        form.show_instance_details.data = current_user.show_instance_details
        form.markdown_editor.data = current_user.markdown_editor
        form.low_bandwidth_mode.data = request.cookies.get('low_bandwidth', '0') == '1'
        form.interface_language.data = current_user.interface_language
        form.federate_votes.data = not current_user.vote_privately
        form.microblog_feed.data = current_user.microblog_feed
        form.microblog_privacy.data = 'private' if current_user.microblogs_private else 'public'
        form.feed_auto_follow.data = current_user.feed_auto_follow
        form.feed_auto_leave.data = current_user.feed_auto_leave
        form.read_languages.data = current_user.read_language_ids
        form.page_length.data = current_user.page_length
        if request.cookies.get('compact_level', None) is None and current_app.config['HTTP_PROTOCOL'] == 'mixed':
            form.compaction.data = 'compact-min compact-max'
        else:
            form.compaction.data = request.cookies.get('compact_level', '')
        form.accept_private_messages.data = current_user.accept_private_messages
        form.font.data = current_user.font
        form.keyboard_shortcuts.data = current_user.keyboard_shortcuts
        form.profiles_layout.data = current_user.profiles_layout
        form.reading_style.data = current_user.reading_style
        form.code_style.data = current_user.code_style or 'fruity'
        form.additional_css.data = current_user.additional_css
        form.show_subscribed_communities.data = current_user.show_subscribed_communities
        form.profile_community_posts.data = current_user.profile_community_posts
        form.profile_comments.data = current_user.profile_comments
        form.profile_followers.data = profile_privacy.followers_of(current_user)
        form.manually_approves_followers.data = current_user.ap_manually_approves_followers
        form.max_hours_per_day.data = request.cookies.get('max_hours_per_day', '')
        form.max_hours_change_restriction.data = request.cookies.get('max_hours_change_restriction', 'anytime')

    return render_template('user/edit_settings.html', title=_('Change settings'), form=form, user=current_user)


@bp.route('/user/connect_oauth', methods=['GET', 'POST'])
@login_required
def connect_oauth():
    user = User.query.filter_by(id=current_user.id, deleted=False, banned=False, ap_id=None).first()
    if user is None:
        abort(404)

    # Check if any OAuth providers are connected
    oauth_connections = {
        'google': user.google_oauth_id is not None,
        'discord': user.discord_oauth_id is not None,
        'mastodon': user.mastodon_oauth_id is not None
    }

    from app.auth.util import oauth_client_id  # cycle: app.auth.util's imports reach this module, mid-import when it loads
    onion = is_onion_request()   # the redirect_uri would name the onion host to the provider
    oauth_providers = {
        'google': not onion and oauth_client_id('google') != '',
        'mastodon': not onion and oauth_client_id('mastodon') != '',
        'discord': not onion and oauth_client_id('discord') != ''
    }

    # Handle disconnect requests
    if request.method == 'POST':
        provider = request.form.get('disconnect_provider')
        if provider in oauth_connections:
            # D1073: never disconnect the account's last way to log in
            other_providers = [name for name, connected in oauth_connections.items() if connected and name != provider]
            if not user.password_hash and user.passkeys.count() == 0 and not other_providers:
                flash(_('This is the only way you can log in. Set a password first, then disconnect '
                        '%(provider)s.', provider=provider.capitalize()), 'error')
                return redirect(url_for('user.connect_oauth'))
            if provider == 'google':
                user.google_oauth_id = None
            elif provider == 'discord':
                user.discord_oauth_id = None
            elif provider == 'mastodon':
                user.mastodon_oauth_id = None

            db.session.commit()
            flash(_('Your %(provider)s account has been disconnected.', provider=provider.capitalize()), 'success')
            return redirect(url_for('user.connect_oauth'))

    return render_template('user/connect_oauth.html', title=_('Connect OAuth'), user=user,
                           oauth_providers=oauth_providers,
                           oauth_connections=oauth_connections)


@bp.route('/user/settings/import_export', methods=['GET', 'POST'])
@login_required
def user_settings_import_export():
    user = User.query.filter_by(id=current_user.id, deleted=False, banned=False, ap_id=None).first()
    if user is None:
        abort(404)
    form = ImportExportForm()
    # separate if to handle just the 'Export' button being clicked
    if form.export_settings.data and form.validate():
        # get the user settings for this user
        buffer = export_user_settings(user)

        # confirmation displayed to user when the page loads up again
        flash(_('Export Complete.'))

        # send the file to the user as a download
        # the as_attachment=True results in flask
        # redirecting to the current page, so no
        # url_for needed here
        return send_file(buffer, download_name=f'{user.user_name}_piefed_settings.json', as_attachment=True,
                         mimetype='application/octet-stream')
    elif form.validate_on_submit():
        import_file = request.files.get('import_file')
        if import_file and import_file.filename != '':
            file_ext = os.path.splitext(import_file.filename)[1].lower()
            if file_ext not in ('.json', '.csv'):
                abort(400)

            imported_data = import_file.stream.read(SETTINGS_IMPORT_MAX_BYTES + 1)
            if len(imported_data) > SETTINGS_IMPORT_MAX_BYTES:
                flash(_('That file is too large to import.'), 'error')
                return redirect(url_for('user.user_settings_import_export'))
            if file_ext == '.csv':   # a Mastodon follows export: the task reads it as a settings file's followed_users
                try:
                    handles = mastodon_csv_handles(imported_data)
                except csv.Error:
                    flash(_('Could not read this file; export it again as a UTF-8 CSV'), 'error')
                    return redirect(url_for('user.user_settings_import_export'))
                imported_data = python_json.dumps({'followed_users': handles[:IMPORT_MAX_ENTRIES]}).encode()

            queue_settings_import(user, imported_data)

            flash(_('Your subscriptions, follows and blocks are being imported. If you have many it could take a few '
                    'minutes.'))

        db.session.commit()

        flash(_('Your changes have been saved.'), 'success')
        return redirect(url_for('user.user_settings_import_export'))

    return render_template('user/import_export.html', title=_('Import & Export'), form=form, user=current_user)


@bp.route('/user/<int:user_id>/notification', methods=['POST'])  # POST only: CSRF (GET residue)
@fragment_or_back(to_user)   # modern UI P1: a plain form POST goes back to the page
@login_required
def user_notification(user_id: int):
    return shared_user.subscribe_user(user_id, None, SRC_WEB)


@bp.route('/u/<actor>/ban', methods=['GET', 'POST'])
@login_required
def ban_profile(actor):
    form = BanUserForm()
    actor = actor.strip()
    user = user_for_actor(actor)
    if user is None:
        abort(404)
    # the rule every API's ban follows too (app.permissions.ban_refusal)
    refusal = ban_refusal(current_user, user)
    if refusal != 'forbidden':
        if refusal == 'cannot_ban_self':
            flash(_('You cannot ban yourself.'), 'error')
            goto = safe_redirect_target(request.args.get('redirect'), f'/u/{actor}')
            return redirect(goto)
        # D1178: only an admin may ban an admin, and nobody may ban user 1. RB6: a holder scoped to a domain bans no
        # one who holds a role.
        elif refusal is not None:
            flash(_('You cannot ban an administrator.') if refusal == 'cannot_ban_admin'
                  else _('You cannot ban someone who holds a role.'), 'error')
            goto = safe_redirect_target(request.args.get('redirect'), f'/u/{actor}')
            return redirect(goto)
        else:
            if form.validate_on_submit():
                form.person_id = user.id
                shared_user.ban_user(form, SRC_WEB, None)
                goto = safe_redirect_target(request.args.get('redirect'), f'/u/{actor}')
                return redirect(goto)

            form.ip_address.data = True
            form.purge.data = True
            if not may_act_on_user(current_user, user, 'manage users'):
                form.purge.render_kw = {'disabled': True}
                form.purge.data = False
            if not has_real_ip(user):
                form.ip_address.render_kw = {'disabled': True}
                form.ip_address.data = False

            return render_template('user/user_ban.html', form=form, title=_('Ban %(name)s', name=actor), user=user)
    else:
        abort(401)


@bp.route('/u/<actor>/unban', methods=['POST'])
@login_required
def unban_profile(actor):
    actor = actor.strip()
    user = user_for_actor(actor, allow_banned=True)
    if user is None:
        abort(404)
    refusal = unban_refusal(current_user, user)   # every API's unban follows it too
    if refusal != 'forbidden':
        if refusal == 'cannot_unban_self':
            flash(_('You cannot unban yourself.'), 'error')
        else:
            shared_user.unban_user({'person_id': user.id}, SRC_WEB, None)
            flash(_('%(actor)s has been unbanned.', actor=actor))
    else:
        abort(401)

    goto = safe_redirect_target(request.args.get('redirect'), f'/u/{actor}')
    return redirect(goto)


@bp.route('/u/<actor>/block', methods=['POST'])
@login_required
def block_profile(actor):
    actor = actor.strip()
    user = user_for_actor(actor)
    if user is None:
        abort(404)

    if user.id == current_user.id:
        flash(_('You cannot block yourself.'), 'error')
    else:
        existing_block = UserBlock.query.filter_by(blocker_id=current_user.id, blocked_id=user.id).first()
        if not existing_block:
            block = UserBlock(blocker_id=current_user.id, blocked_id=user.id)
            db.session.add(block)
            db.session.execute(
                text('DELETE FROM "notification_subscription" WHERE entity_id = :current_user AND user_id = :user_id'),
                {'current_user': current_user.id, 'user_id': user.id})
            db.session.commit()

        if not user.is_local():
            ...
            # federate block

        flash(_('%(actor)s has been blocked.', actor=actor))
        cache.delete_memoized(blocked_users, current_user.id)

    if request.headers.get('HX-Request'):
        resp = make_response()
        curr_url = request.headers.get('HX-Current-Url')

        if "/user/" in curr_url:
            resp.headers['HX-Redirect'] = curr_url
        else:
            resp.headers['HX-Redirect'] = url_for("main.index")

        return resp

    goto = safe_redirect_target(request.args.get('redirect'), f'/u/{actor}')
    return redirect(goto)


@bp.route('/u/<actor>/block_instance', methods=['POST'])
@login_required
def user_block_instance(actor):
    actor = actor.strip()
    user = user_for_actor(actor)
    if user is None:
        abort(404)

    # D1035. A profile on the caller's own instance would block the caller's whole home domain. A sister
    # domain's local profile is blockable, but has no `ap_domain`, so the flash names the instance row's domain.
    if user.instance_id is None or user.instance_id == current_user.instance_id:
        flash(_('You cannot block this instance.'), 'error')
        return redirect(safe_redirect_target(request.args.get('redirect'), f'/u/{actor}'))

    block_remote_instance(user.instance_id, SRC_WEB)
    instance_domain = user.instance.domain
    flash(_('Content from %(name)s will be hidden.', name=instance_domain))

    if request.headers.get('HX-Request'):
        resp = make_response()
        curr_url = request.headers.get('HX-Current-Url')

        if instance_domain in curr_url:
            resp.headers["HX-Redirect"] = url_for("main.index")
        elif "/u/" in curr_url:
            resp.headers["HX-Redirect"] = url_for("main.index")
        else:
            resp.headers["HX-Redirect"] = curr_url

        return resp

    goto = safe_redirect_target(request.args.get('redirect'), f'/u/{actor}')
    return redirect(goto)


@bp.route('/u/<actor>/unblock', methods=['POST'])
@login_required
def unblock_profile(actor):
    actor = actor.strip()
    user = user_for_actor(actor)
    if user is None:
        abort(404)

    if user.id == current_user.id:
        flash(_('You cannot unblock yourself.'), 'error')
    else:
        existing_block = UserBlock.query.filter_by(blocker_id=current_user.id, blocked_id=user.id).first()
        if existing_block:
            db.session.delete(existing_block)
            db.session.commit()

        if not user.is_local():
            ...
            # federate unblock

        flash(_('%(actor)s has been unblocked.', actor=actor))
        cache.delete_memoized(blocked_users, current_user.id)

    if request.headers.get('HX-Request'):
        resp = make_response()
        curr_url = request.headers.get('HX-Current-Url')
        resp.headers['HX-Redirect'] = curr_url

        return resp

    goto = safe_redirect_target(request.args.get('redirect'), f'/u/{actor}')
    return redirect(goto)


@bp.route('/u/<actor>/report', methods=['GET', 'POST'])
@login_required
def report_profile(actor):
    # D1033. A banned account may not generate moderator workload. Every report
    # writes a Report row AND a Notification for every admin, so without this a
    # banned user could flood the admin queue from an account that is already
    # barred from posting. Measured: `PROBE u1 reports created: 1 / admin
    # notifications: 1`. The same check, for the same reason, as
    # `community_report` (app/community/routes.py).
    if current_user.banned:
        return show_ban_message()

    user = user_for_actor(actor)
    if user is None:
        abort(404)

    # D1034. Reporting yourself created a real report, notified every admin and
    # incremented `user.reports` -- which is the counter the "already assessed"
    # message and the admin queue's ordering both read. Measured:
    # `PROBE u2 reports created: 1`. The sibling actions on this profile
    # (block, unblock, ban, delete) all refuse self-targeting; this one did not.
    if user.id == current_user.id:
        flash(_('You cannot report yourself.'), 'error')
        return redirect(safe_redirect_target(request.args.get('redirect'), f'/u/{actor}'))

    form = ReportUserForm()

    if user and user.reports == -1:  # When a mod decides to ignore future reports, user.reports is set to -1
        flash(_('Moderators have already assessed reports regarding this person, no further reports are necessary.'),
              'warning')

    if user and not user.banned:
        if form.validate_on_submit():

            if user.reports == -1:
                flash(_('%(user_name)s has already been reported, thank you!', user_name=actor))
                goto = safe_redirect_target(request.args.get('redirect'), f'/u/{actor}')
                return redirect(goto)

            # D1037. `User.instance_id` is nullable, and `source_instance.domain`
            # below was read unguarded -- `AttributeError: 'NoneType' object has
            # no attribute 'domain'`, measured, a 500 on an ordinary report. The
            # guard that fixes that is on the `.domain` read; this `if
            # user.instance_id` only avoids `db.session.get(Instance, None)`,
            # which answers None but emits a SQLAlchemy warning on the way.
            source_instance = db.session.get(Instance, user.instance_id) if user.instance_id else None
            targets_data = {'gen': '0',
                            'suspect_user_id': user.id,
                            'suspect_user_user_name': user.stored_link(),
                            'source_instance_id': user.instance_id,
                            'source_instance_domain': source_instance.domain if source_instance else None,
                            'reporter_id': current_user.id,
                            'reporter_user_name': current_user.stored_link(),
                            # D1392. The federated twin of this report
                            # (app/activitypub/util.py:3904) puts `reasons` and
                            # `description` in the same dict, and
                            # app/templates/user/notifs/20.html's `user_reported`
                            # block renders them in a "More details" panel guarded
                            # by `{% if notification.targets.reasons or
                            # notification.targets.description %}`. Without them
                            # here the panel stayed closed, so an admin could see
                            # WHY a user was reported from a peer and not why one
                            # of their own members reported somebody -- the
                            # report's own columns, set two lines below from this
                            # very form.
                            'reasons': form.reasons_to_string(form.reasons.data),
                            'description': form.description.data,
                            }
            report = Report(reasons=form.reasons_to_string(form.reasons.data),
                            description=form.description.data,
                            type=REPORT_TYPE_USER,
                            reporter_id=current_user.id,
                            suspect_user_id=user.id, 
                            source_instance_id=current_user.instance_id,
                            targets=targets_data)
            db.session.add(report)
            db.session.commit()  # Need to commit to get an id

            # Add the report id to the targets data
            targets_data['report_id'] = report.id
            report.targets = targets_data

            # Notify site admin
            already_notified = set()
            for admin in recipients_for('administer all users', on=user):
                if admin.id not in already_notified:
                    notify = Notification(title='Reported user', url='/admin/reports', user_id=admin.id,
                                          author_id=current_user.id, notif_type=NOTIF_REPORT,
                                          subtype='user_reported',
                                          targets=targets_data)
                    db.session.add(notify)
                    admin.unread_notifications += 1
            user.reports += 1
            db.session.commit()

            if form.report_remote.data:
                shared_user.forward_person_report(report, user)

            flash(_('%(user_name)s has been reported, thank you!', user_name=actor))
            goto = safe_redirect_target(request.args.get('redirect'), f'/u/{actor}')
            return redirect(goto)
        elif request.method == 'GET':
            form.report_remote.data = True

    return render_template('user/user_report.html', title=_('Report user'), form=form, user=user)


@bp.route('/u/<actor>/delete', methods=['POST'])
@login_required
def delete_profile(actor):
    actor = actor.strip()
    user = user_for_actor(actor)
    if user is None:
        abort(404)
    if may_act_on_user(current_user, user, 'manage users'):
        if user.id == current_user.id:
            flash(_('You cannot delete yourself.'), 'error')
        else:
            if user.id == 1:
                flash('This user cannot be deleted.')
                return redirect(safe_redirect_target(request.args.get('redirect'), f'/u/{actor}'))
            # D1038. These two flags are read BEFORE `delete_dependencies()`,
            # which executes `DELETE FROM "role_grant" WHERE user_id = ...`.
            # Read afterwards, as they were, `is_admin()` and `is_staff()` --
            # which both walk `self.roles` -- could only ever answer False, so
            # the warning below was dead code for every account it was written
            # for. (`is_admin()` also returns True for user id 1, and user 1
            # cannot be deleted, so that arm was unreachable too.)
            was_privileged = holds_any_grant(user.id)
            was_instance_admin = user.is_instance_admin()

            end_subscriptions_of(user)
            user.banned = True
            user.deleted = True
            user.deleted_by = current_user.id
            user.delete_dependencies()
            db.session.commit()

            add_to_modlog('delete_user', actor=current_user, target_user=user, link_text=user.display_name(), link=user.link())

            if was_instance_admin:
                flash(_('Deleted user was a remote instance admin.'), 'warning')
            if was_privileged:
                flash(_('Deleted user with role permissions.'), 'warning')
            flash(_('%(actor)s has been deleted.', actor=actor))
    else:
        abort(401)

    goto = safe_redirect_target(request.args.get('redirect'), f'/u/{actor}')
    return redirect(goto)


@bp.route('/user/community/<int:community_id>/unblock', methods=['POST'])
@login_required
def user_community_unblock(community_id):
    community = db.session.get(Community, community_id) or abort(404)
    existing_block = CommunityBlock.query.filter_by(user_id=current_user.id, community_id=community.id).first()
    if existing_block:
        db.session.delete(existing_block)
        db.session.commit()
        cache.delete_memoized(blocked_communities, current_user.id)
        flash(_('%(community_name)s has been unblocked.', community_name=community.display_name()))

    if request.headers.get('HX-Request'):
        resp = make_response()
        curr_url = request.headers.get('HX-Current-Url')

        if "/user/" in curr_url:
            resp.headers['HX-Redirect'] = curr_url
        else:
            resp.headers['HX-Redirect'] = url_for("main.index")

        return resp

    goto = safe_redirect_target(request.args.get('redirect'), url_for('user.user_settings_filters'))
    return redirect(goto)


@bp.route('/user/flair/<int:flair_id>/unblock', methods=['POST'])
@login_required
def user_flair_unblock(flair_id):
    flair = db.session.get(CommunityFlair, flair_id) or abort(404)
    existing_block = CommunityFlairBlock.query.filter_by(user_id=current_user.id, community_flair_id=flair.id).first()
    if existing_block:
        db.session.delete(existing_block)
        db.session.commit()
        flash(_('%(flair_name)s has been unblocked.', flair_name=flair.flair))

    if request.headers.get('HX-Request'):
        resp = make_response()
        curr_url = request.headers.get('HX-Current-Url')

        if "/user/" in curr_url:
            resp.headers['HX-Redirect'] = curr_url
        else:
            resp.headers['HX-Redirect'] = url_for("main.index")

        return resp

    goto = safe_redirect_target(request.args.get('redirect'), url_for('user.user_settings_filters'))
    return redirect(goto)


@bp.route('/delete_account', methods=['GET', 'POST'])
@login_required
def delete_account():
    form = DeleteAccountForm()

    # D1036. This guard was on the GET branch ONLY, so the refusal it states
    # was advice rather than a rule: user 1 could delete their own account by
    # POSTing the form directly. Measured: `PROBE u4 founder banned? True
    # email: deleted_1@deleted.com`. User 1 is the instance's first
    # administrator and is the account every other route special-cases
    # (`delete_profile` refuses it too), so an instance that lost it would have
    # no way back.
    if current_user.id == 1:
        flash(_('This user cannot be deleted.'))
        return redirect(url_for('main.index'))

    if form.validate_on_submit():
        delete_own_account(current_user)
        logout_user()
        flash(_('Account deletion in progress. Give it a few minutes.'), 'success')
        return redirect(url_for('main.index'))
    return render_template('user/delete_account.html', title=_('Delete my account'), form=form, user=current_user)


def delete_own_account(user: User) -> None:
    """`user` deletes their own account: their subscriptions end, it is hidden at once, and the deletion is sent out
    in the background. Not user 1, which the caller refuses. The settings page's and Lemmy's delete_account."""
    end_subscriptions_of(user)
    user.delete_dependencies()
    user.banned = True
    user.email = f'deleted_{user.id}@deleted.com'
    user.deleted_by = user.id
    db.session.commit()
    if current_app.debug:
        send_deletion_requests(user.id)
    else:
        send_deletion_requests.delay(user.id)


@celery.task
def send_deletion_requests(user_id):
    user = db.session.get(User, user_id)
    if user:
        # unsubscribe
        communities = CommunityMember.query.filter_by(user_id=user_id).all()
        for membership in communities:
            community = db.session.get(Community, membership.community_id)
            unsubscribe_from_community(community, user)

        instances = Instance.query.filter(Instance.dormant == False, Instance.gone_forever == False).all()
        payload = {
            "@context": default_context(),
            "actor": user.public_url(),
            "id": activity_id('delete', user),
            "object": user.public_url(),
            "to": [
                "https://www.w3.org/ns/activitystreams#Public"
            ],
            "removeData": True,
            "type": "Delete"
        }
        hosted = hosted_instance_ids()
        for instance in instances:
            if instance.inbox and instance.online() and instance.id not in hosted:  # nothing goes to a domain of our own
                send_post_request(instance.inbox, payload, user.private_key, f"{user.public_url()}#main-key")

        user.banned = True
        user.deleted = True

        db.session.commit()


@bp.route('/notifications/unread_count', methods=['GET'])
@login_required
def notifications_unread_count():
    """The badge's count on this storefront (unread_shown), for the live badge, which an SSE event tells only that the
    count changed (follow-up F6, N1)."""
    return jsonify({'num_notifs': unread_shown(current_user)})


@bp.route('/notifications', methods=['GET', 'POST'])
@login_required
def notifications():
    # Update unread notifications count, just to be sure
    current_user.unread_notifications = Notification.query.filter_by(user_id=current_user.id, read=False).count()
    db.session.commit()

    type_ = request.args.get('type', '')
    current_filter = type_
    has_notifications = False

    notification_types = defaultdict(int)
    notification_links = defaultdict(set)
    notification_list = Notification.query.filter_by(user_id=current_user.id).order_by(
        desc(Notification.created_at)).limit(50).all()

    # Build a list of the types of notifications this person has, by going through all their notifications
    unread = 0
    for notification in notification_list:
        has_notifications = True
        if notification.notif_type != NOTIF_DEFAULT:
            if notification.read:
                notification_types[notif_id_to_string(notification.notif_type)] += 0
            else:
                notification_types[notif_id_to_string(notification.notif_type)] += 1
                unread += 1
            notification_links[notif_id_to_string(notification.notif_type)].add(notification.notif_type)

    notification_list = Notification.query.filter_by(user_id=current_user.id)

    # filter by type
    if type_:
        if type_ == 'Unread':
            notification_list = notification_list.filter(Notification.read == False)
        else:
            # D1068. D1043's shape at its SECOND site: `?type=abc` was
            # `ValueError: invalid literal for int() with base 10: 'abc'` here
            # too, and fixing `notifications_all_read` did not touch this one --
            # fact 478's lesson, one slice later. An unusable filter shows
            # everything, which is what an absent filter already does.
            try:
                type_ = tuple(int(x.strip()) for x in type_.strip('{}').split(','))  # convert '{41, 10}' to a tuple containing 41 and 10
                notification_list = notification_list.filter(Notification.notif_type.in_(type_))
            except ValueError:
                current_filter = ''

    notification_list = notification_list.order_by(desc(Notification.created_at)).limit(50).all()
    # which are about something hidden here, for the page at once: one query per model (follow-up F6, N-m4)
    hidden_ids = {notification.id for notification, hidden in
                  zip(notification_list, hidden_notifications(notification_list)) if hidden}

    return render_template('user/notifications.html', title=_('Notifications'), notifications=notification_list,
                           hidden_notification_ids=hidden_ids,
                           notification_types=notification_types, has_notifications=has_notifications, unread=unread,
                           user=current_user, notification_links=notification_links, current_filter=current_filter,
                           site=g.site, markdown_to_html=markdown_to_html,
                           )


def notification_template(notification) -> str:
    """The template of `notification`'s row: its type's, or only the note when it is about something hidden here."""
    return 'user/notifs/hidden.html' if notification_hidden(notification) else \
        f'user/notifs/{notification.notif_type}.html'


@bp.route('/notification/<int:notification_id>/goto', methods=['GET', 'POST'])
@login_required
def notification_goto(notification_id):
    notification = db.session.get(Notification, notification_id) or abort(404)
    if notification.user_id == current_user.id:
        href = notification_href(notification)
        if path_hidden_here(href):
            abort(404)   # what its page would answer, with no Location to spell its name (follow-up F6)
        if off_this_host(href):
            href = None   # never sent off this host from here: to the notifications, as for one with no link
        if not notification.read:
            current_user.unread_notifications -= 1
        notification.read = True
        db.session.commit()

        if notification.url == "/admin/reports" and notification.targets and "report_id" in notification.targets:
            dest_url = notification.url + f"#report_{notification.targets['report_id']}"
        else:
            dest_url = href or url_for('user.notifications')

        return redirect(dest_url)
    else:
        abort(403)


@bp.route('/notification/<int:notification_id>/delete', methods=['GET', 'POST'])
@login_required
def notification_delete(notification_id):
    notification = db.session.get(Notification, notification_id) or abort(404)
    if notification.user_id == current_user.id:
        shared_user.delete_notifications(current_user, [notification])
        if request.headers.get("HX-Request"):
            return ""
    return redirect(url_for('user.notifications'))


@bp.route('/notification/<int:notification_id>/read', methods=['POST'])
@fragment_or_back('/notifications')   # modern UI P1: a plain form POST goes back to the list
@login_required
def notification_read(notification_id):
    notification = db.session.get(Notification, notification_id) or abort(404)
    if notification.user_id == current_user.id:
        if not notification.read:
            current_user.unread_notifications -= 1
        notification.read = True
        db.session.commit()
        return render_template(notification_template(notification), notification=notification,
                               markdown_to_html=markdown_to_html)
    else:
        abort(403)


@bp.route('/notification/<int:notification_id>/unread', methods=['POST'])
@fragment_or_back('/notifications')   # modern UI P1: a plain form POST goes back to the list
@login_required
def notification_unread(notification_id):
    notification = db.session.get(Notification, notification_id) or abort(404)
    if notification.user_id == current_user.id:
        if notification.read:
            current_user.unread_notifications += 1
        notification.read = False
        db.session.commit()
        return render_template(notification_template(notification), notification=notification,
                               markdown_to_html=markdown_to_html)
    else:
        abort(403)


# D1044. POST-only, the D955 shape again and the last of D988's eleven to be
# fixed: `login_required` validates CSRF only for POST, so while this accepted
# GET an <img src="/notifications/all_read"> marked every one of the viewer's
# notifications read. Measured: `PROBE v3 status: 302 unread rows: 0` for a
# bare GET.
@bp.route('/notifications/all_read', methods=['POST'])
@login_required
def notifications_all_read():
    notif_type = request.args.get('type', '')
    original_notif_type = notif_type
    if notif_type == '' or notif_type == 'Unread':
        db.session.execute(text('UPDATE notification SET read=true WHERE user_id = :user_id'),
                           {'user_id': current_user.id})
    else:
        # D1043. `int(x)` on a query parameter: `?type=abc` was
        # `ValueError: invalid literal for int() with base 10: 'abc'`,
        # measured -- a 500 from a URL anyone could construct. An unusable
        # filter means "all of them", which is what the empty filter above
        # already means.
        try:
            notif_type = tuple(int(x.strip()) for x in
                               notif_type.strip('{}').split(','))  # convert '{41, 10}' to a tuple containing 41 and 10
        except ValueError:
            db.session.execute(text('UPDATE notification SET read=true WHERE user_id = :user_id'),
                               {'user_id': current_user.id})
            db.session.commit()
            flash(_('All notifications marked as read.'))
            return redirect(url_for('user.notifications', type=original_notif_type))
        db.session.execute(
            text('UPDATE notification SET read=true WHERE notif_type IN :notif_type AND user_id = :user_id'),
            {'notif_type': notif_type, 'user_id': current_user.id})
    db.session.commit()
    flash(_('All notifications marked as read.'))
    return redirect(url_for('user.notifications', type=original_notif_type))


def import_settings(redis_key, user_id=None):
    user_id = current_user.id if user_id is None else user_id
    if current_app.debug:
        import_settings_task(user_id, redis_key)
    else:
        import_settings_task.delay(user_id, redis_key)


def queue_settings_import(user: User, imported_data: bytes) -> None:
    """Import a settings file (Lemmy's export format, which PieFed's export also writes) for `user` in the background:
    it waits in Redis for the task, over the onion in the RAM-only onion store (app/onion_store.py). The settings page's
    and Lemmy's import_settings; the caller has checked its size."""
    redis_key = f"import:{user.id}:{gibberish(15)}"
    with onion_store_needed():
        request_redis().set(redis_key, imported_data, ex=3600)
    import_settings(redis_key, user.id)


def settings_import_store(redis_key: str):
    """The Redis an uploaded settings file waits in: the main one, or the onion store for a file uploaded over the
    onion. The task is not told which (a task records nothing of the onion), and the key is random, so it looks."""
    return app_pkg.redis_client if app_pkg.redis_client.exists(redis_key) else app_pkg.onion_redis_client


def import_follow(user: User, target) -> bool:
    """`user` follows `target`, an imported followed_users entry as find_actor_or_create resolved it, unless it is
    not a person, is `user`, is hidden from `user` (a local-only domain's account, seen from another domain), or a
    block stands between them: the rules move_account_followers applies to a moved follow, since an import is the
    same move made by hand, and the visibility rule follow_user applies through found_here. Returns whether it was
    followed (or already was)."""
    if not isinstance(target, User) or target.id == user.id or target.banned or target.deleted:
        return False
    if actor_hidden_from(user, target):   # the task has no request, so found_here would judge as the primary domain
        return False
    if user.has_blocked_user(target.id) or user.has_blocked_instance(target.instance_id) or \
            target.has_blocked_user(user.id) or refuses_remote_contact(user, target):
        return False
    shared_user.follow_user_as(user, target)
    return True


@celery.task
def import_settings_task(user_id, redis_key):
    from app.api.alpha.utils.misc import get_resolve_object  # cycle: app.api.alpha.utils.misc imports app.api.alpha.utils.community, mid-import when this module loads

    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                user = session.get(User, user_id)
                # D1048. The task is queued and runs later, so the account can
                # be gone by the time it does -- and every arm below
                # dereferences `user`. Measured, with an empty import file:
                # `AttributeError: 'NoneType' object has no attribute 'id'`.
                # D992's shape, in a background task rather than a route.
                if user is None:
                    return
                upload = settings_import_store(redis_key)
                contents_json = settings_import_contents(upload.get(redis_key))

                # Follow communities
                for community_ap_id in import_entries(contents_json, 'followed_communities'):
                    community = find_actor_or_create(community_ap_id, community_only=True, retry=True)
                    if community and not community.is_gone():   # interop C1 item 10: a gone Group takes no new members
                        if community.posts.count() == 0:
                            server, name = extract_domain_and_actor(community.ap_profile_id)
                            if current_app.debug:
                                retrieve_mods_and_backfill(community.id, server, name)
                            else:
                                retrieve_mods_and_backfill.delay(community.id, server, name)
                        if community_membership(user, community) != SUBSCRIPTION_MEMBER and community_membership(
                                user, community) != SUBSCRIPTION_PENDING:
                            if not community.is_local():
                                # send ActivityPub message to remote community, asking to follow. Accept message will be sent to our shared inbox
                                join_request = CommunityJoinRequest(user_id=user.id, community_id=community.id)
                                session.add(join_request)
                                existing_member = session.query(CommunityMember).filter_by(user_id=user.id,
                                                                                  community_id=community.id).first()
                                if not existing_member:
                                    member = CommunityMember(user_id=user.id, community_id=community.id)
                                    session.add(member)
                                    if community.subscriptions_count is None:
                                        community.subscriptions_count = 0
                                    # Only increment subscriptions_count for local users (ap_id == None)
                                    if user.ap_id is None:
                                        community.subscriptions_count += 1
                                    # For remote communities, total_subscriptions_count comes from ActivityPub, not local tracking
                                    session.commit()
                                if not community.instance.gone_forever:
                                    follow = {
                                        "actor": user.public_url(),
                                        "to": [community.public_url()],
                                        "object": community.public_url(),
                                        "type": "Follow",
                                        "id": activity_id('follow', user, join_request.uuid)
                                    }
                                    send_post_request(community.ap_inbox_url, follow, user.private_key,
                                                      user.public_url() + '#main-key')
                            else:  # for local communities, joining is instant
                                banned = user_banned_from_community(user.id, community.id)  # D995
                                if not banned:
                                    existing_member = session.query(CommunityMember).filter_by(user_id=user.id,
                                                                                      community_id=community.id).first()
                                    if not existing_member:
                                        member = CommunityMember(user_id=user.id, community_id=community.id)
                                        session.add(member)
                                        # Only increment subscriptions_count for local users (ap_id == None)
                                        if user.ap_id is None:
                                            community.subscriptions_count += 1
                                        # For local communities, total_subscriptions_count = local + remote users
                                        community.total_subscriptions_count += 1
                                        session.commit()
                            cache.delete_memoized(community_membership, user, community)

                for community_ap_id in import_entries(contents_json, 'blocked_communities'):
                    community = find_actor_or_create(community_ap_id, community_only=True, retry=True)
                    if community:
                        existing_block = session.query(CommunityBlock).filter_by(user_id=user.id, community_id=community.id).first()
                        if not existing_block:
                            block = CommunityBlock(user_id=user.id, community_id=community.id)
                            session.add(block)


                for user_ap_id in import_entries(contents_json, 'blocked_users'):
                    blocked_user = find_actor_or_create(user_ap_id, retry=True)
                    if blocked_user:
                        existing_block = session.query(UserBlock).filter_by(blocker_id=user.id, blocked_id=blocked_user.id).first()
                        if not existing_block:
                            user_block = UserBlock(blocker_id=user.id, blocked_id=blocked_user.id)
                            session.add(user_block)
                            if not blocked_user.is_local():
                                ...  # todo: federate block

                for user_note in import_entries(contents_json, 'user_notes'):
                    note_target = find_actor_or_create(user_note['target'], retry=True)
                    if note_target:
                        session.add(UserNote(user_id=user.id, target_id=note_target.id,
                                                body=import_note_text(user_note)))

                cache.delete_memoized(user_notes, user.id)

                for instance_domain in import_entries(contents_json, 'blocked_instances'):
                    instance = Instance.query.filter(Instance.domain == instance_domain).first()
                    if instance:
                        session.add(InstanceBlock(user_id=user.id, instance_id=instance.id))

                # After the blocks, so that a block in the same file is honoured
                for followed_ap_id in import_entries(contents_json, 'followed_users'):
                    import_follow(user, find_actor_or_create(followed_ap_id, retry=True))

                for ap_id in import_entries(contents_json, 'saved_posts'):
                    try:
                        post = get_resolve_object(None, {"q": ap_id}, user_id=user.id, recursive=True)
                        if post:
                            existing_bookmark = session.query(PostBookmark).filter_by(post_id=post.id, user_id=user.id).first()
                            if not existing_bookmark:
                                session.add(PostBookmark(post_id=post.id, user_id=user.id))
                    except Exception:
                        continue

                for ap_id in import_entries(contents_json, 'saved_comments'):
                    try:
                        reply = get_resolve_object(None, {"q": ap_id}, user_id=user.id, recursive=True)
                        if reply:
                            existing_bookmark = session.query(PostReplyBookmark).filter_by(post_reply_id=reply.id, user_id=user.id).first()
                            if not existing_bookmark:
                                session.add(PostReplyBookmark(post_reply_id=reply.id, user_id=user.id))
                    except Exception:
                        continue

                session.commit()
                cache.delete_memoized(blocked_communities, user.id)
                cache.delete_memoized(blocked_or_banned_instances, user.id)
                cache.delete_memoized(blocked_users, user.id)
                cache.delete_memoized(blocked_domains, user.id)
                cache.delete_memoized(alpha_views.user_view)

                upload.delete(redis_key)

        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


ACCOUNT_ALIASES_MAX = 10


def alias_refusal(handle: str) -> str | None:
    """Why this server would refuse to look up `handle` (a name@host handle or an actor URL), or None. The rules and
    their order are validate_remote_actor's (app/activitypub/actor.py), which refuses silently: without this the page
    could only say "no account was found" for an account that exists on a server blocked here."""
    host = (urlsplit(handle).hostname or '') if '://' in handle else handle.rpartition('@')[2]
    host = host.lower()
    if not host or is_hosted_server(host):
        return None
    if get_setting('use_allowlist', False):
        if not instance_allowed(host):
            return _('%(server)s is not on this server\'s allowlist, so its accounts cannot be aliases.', server=host)
    elif instance_banned(host):
        return _('%(server)s is blocked by this server, so its accounts cannot be aliases.', server=host)
    if actor_contains_blocked_words(handle):
        return _('That address contains a word blocked on this server.')
    return None


@bp.route('/user/settings/aliases', methods=['GET', 'POST'])
@login_required
def user_settings_aliases():
    """Account migration: the old accounts this one is also known as (ActivityPub `alsoKnownAs`). Mastodon moves an
    account only to one that names it there, so a user moving here names the old account first, then starts the move
    on the old server."""
    user = User.query.filter_by(id=current_user.id, deleted=False, banned=False, ap_id=None).first()
    if user is None:
        abort(404)
    form = AccountAliasForm()
    if form.validate_on_submit():
        handle = form.handle.data.strip().removeprefix('@')
        refusal = alias_refusal(handle) if handle else None
        old = None
        if refusal is None and handle:
            try:
                old = find_actor_or_create(handle)
            except Exception:   # an unreachable or malformed server: the same answer as an unknown account
                current_app.logger.info('account alias lookup failed for %r', handle, exc_info=True)
        aliases = list(user.also_known_as or [])
        if refusal:
            form.handle.errors.append(refusal)
        elif isinstance(old, User) and old.is_local():
            form.handle.errors.append(_('That is an account on this server. An alias names an account elsewhere.'))
        elif not isinstance(old, User) or not old.ap_profile_id:
            form.handle.errors.append(_('No account was found at that address on another server, or its server '
                                        'could not be reached. Check the address, e.g. username@example.com.'))
        elif old.ap_profile_id in aliases:
            form.handle.errors.append(_('That account is already an alias.'))
        elif len(aliases) >= ACCOUNT_ALIASES_MAX:
            form.handle.errors.append(_('An account can have at most %(max)d aliases.', max=ACCOUNT_ALIASES_MAX))
        else:
            user.also_known_as = aliases + [old.ap_profile_id]
            db.session.commit()
            flash(_('%(handle)s is now an alias of this account. You can start the move on its server.',
                    handle=old.ap_id or old.ap_profile_id))
            return redirect(url_for('user.user_settings_aliases'))
    return render_template('user/aliases.html', title=_('Account aliases'), user=user, form=form,
                           aliases=list(user.also_known_as or []), remove_form=RemoveAccountAliasForm())


@bp.route('/user/settings/aliases/remove', methods=['POST'])
@login_required
def user_settings_alias_remove():
    user = User.query.filter_by(id=current_user.id, deleted=False, banned=False, ap_id=None).first()
    if user is None:
        abort(404)
    form = RemoveAccountAliasForm()
    if form.validate_on_submit() and form.alias.data in (user.also_known_as or []):
        user.also_known_as = [alias for alias in user.also_known_as if alias != form.alias.data]
        db.session.commit()
        flash(_('Alias removed.'))
    return redirect(url_for('user.user_settings_aliases'))


@bp.route('/user/settings/filters', methods=['GET', 'POST'])
@login_required
def user_settings_filters():
    form = FilterForm()
    if form.validate_on_submit():
        if (form.hide_nsfw.data != 1 or form.hide_nsfl.data != 1) and user_in_restricted_country(current_user):
            flash(_('NSFW content will be hidden due to legal restrictions in your country.'))
        current_user.ignore_bots = form.ignore_bots.data
        current_user.ignore_reposters = form.ignore_reposters.data
        current_user.hide_nsfw = form.hide_nsfw.data
        current_user.hide_nsfl = form.hide_nsfl.data
        current_user.hide_gen_ai = form.hide_gen_ai.data
        current_user.reply_collapse_threshold = form.reply_collapse_threshold.data
        current_user.reply_hide_threshold = form.reply_hide_threshold.data
        current_user.hide_low_quality = form.hide_low_quality.data
        current_user.community_keyword_filter = form.community_keyword_filter.data
        if current_user.ip_address_country and user_in_restricted_country(current_user):
            current_user.hide_nsfw = 1  # Hide nsfw
            current_user.hide_nsfl = 1

        db.session.commit()

        cache.delete_memoized(filtered_out_communities, current_user)

        flash(_('Your changes have been saved.'), 'success')
        return redirect(url_for('user.user_settings_filters'))

    elif request.method == 'GET':
        form.ignore_bots.data = current_user.ignore_bots
        form.ignore_reposters.data = current_user.ignore_reposters
        form.hide_nsfw.data = current_user.hide_nsfw
        form.hide_nsfl.data = current_user.hide_nsfl
        form.hide_gen_ai.data = current_user.hide_gen_ai
        form.reply_collapse_threshold.data = current_user.reply_collapse_threshold
        form.reply_hide_threshold.data = current_user.reply_hide_threshold
        form.hide_low_quality.data = current_user.hide_low_quality
        form.community_keyword_filter.data = current_user.community_keyword_filter
    filters = Filter.query.filter_by(user_id=current_user.id).order_by(Filter.title).all()
    blocked_users = User.query.filter_by(deleted=False).join(UserBlock, UserBlock.blocked_id == User.id). \
        filter(UserBlock.blocker_id == current_user.id)
    blocked_users = without_local_only_actors(blocked_users, User).order_by(User.user_name).all()   # F6
    blocked_communities = Community.query.join(CommunityBlock, CommunityBlock.community_id == Community.id). \
        filter(CommunityBlock.user_id == current_user.id)
    blocked_communities = without_local_only_actors(blocked_communities, Community).order_by(Community.title).all()
    blocked_domains = Domain.query.join(DomainBlock, DomainBlock.domain_id == Domain.id). \
        filter(DomainBlock.user_id == current_user.id).order_by(Domain.name).all()
    blocked_instances = Instance.query.join(InstanceBlock, InstanceBlock.instance_id == Instance.id). \
        filter(InstanceBlock.user_id == current_user.id).order_by(Instance.domain).all()
    blocked_flair = CommunityFlair.query.join(CommunityFlairBlock, CommunityFlairBlock.community_flair_id == CommunityFlair.id). \
        filter(CommunityFlairBlock.user_id == current_user.id).order_by(CommunityFlair.flair).all()

    return render_template('user/filters.html', title=_('Filters'), form=form, filters=filters, user=current_user,
                           blocked_users=blocked_users, blocked_communities=blocked_communities,
                           blocked_domains=blocked_domains, blocked_instances=blocked_instances,
                           blocked_flair=blocked_flair)


@bp.route('/user/settings/filters/add', methods=['GET', 'POST'])
@login_required
def user_settings_filters_add():
    form = KeywordFilterEditForm()
    form.filter_replies.render_kw = {'disabled': True}
    if form.validate_on_submit():
        content_filter = Filter(title=form.title.data, filter_home=form.filter_home.data,
                                filter_posts=form.filter_posts.data,
                                filter_replies=form.filter_replies.data, hide_type=form.hide_type.data,
                                keywords=form.keywords.data,
                                expire_after=form.expire_after.data, user_id=current_user.id)
        db.session.add(content_filter)
        db.session.commit()
        cache.delete_memoized(user_filters_home, current_user.id)
        cache.delete_memoized(user_filters_posts, current_user.id)
        cache.delete_memoized(user_filters_replies, current_user.id)
        cache.delete_memoized(filtered_out_communities, current_user)

        flash(_('Your changes have been saved.'), 'success')
        return redirect(url_for('user.user_settings_filters'))

    return render_template('user/edit_filters.html', title=_('Add filter'), form=form, user=current_user)


@bp.route('/user/settings/filters/<int:filter_id>/edit', methods=['GET', 'POST'])
@login_required
def user_settings_filters_edit(filter_id):
    content_filter = db.session.get(Filter, filter_id) or abort(404)
    if current_user.id != content_filter.user_id:
        abort(401)
    form = KeywordFilterEditForm()
    form.filter_replies.render_kw = {'disabled': True}
    if form.validate_on_submit():
        content_filter.title = form.title.data
        content_filter.filter_home = form.filter_home.data
        content_filter.filter_posts = form.filter_posts.data
        content_filter.filter_replies = form.filter_replies.data
        content_filter.hide_type = form.hide_type.data
        content_filter.keywords = form.keywords.data
        content_filter.expire_after = form.expire_after.data
        db.session.commit()
        cache.delete_memoized(user_filters_home, current_user.id)
        cache.delete_memoized(user_filters_posts, current_user.id)
        cache.delete_memoized(user_filters_replies, current_user.id)
        cache.delete_memoized(filtered_out_communities, current_user)

        flash(_('Your changes have been saved.'), 'success')

        return redirect(url_for('user.user_settings_filters'))
    elif request.method == 'GET':
        form.title.data = content_filter.title
        form.filter_home.data = content_filter.filter_home
        form.filter_posts.data = content_filter.filter_posts
        form.filter_replies.data = content_filter.filter_replies
        form.hide_type.data = content_filter.hide_type
        form.keywords.data = content_filter.keywords
        form.expire_after.data = content_filter.expire_after

    return render_template('user/edit_filters.html', title=_('Edit filter'), form=form, content_filter=content_filter,
                           user=current_user)


@bp.route('/user/settings/filters/<int:filter_id>/delete', methods=['POST'])
@login_required
def user_settings_filters_delete(filter_id):
    content_filter = db.session.get(Filter, filter_id) or abort(404)
    if current_user.id != content_filter.user_id:
        abort(401)
    db.session.delete(content_filter)
    db.session.commit()
    cache.delete_memoized(user_filters_home, current_user.id)
    cache.delete_memoized(user_filters_posts, current_user.id)
    cache.delete_memoized(user_filters_replies, current_user.id)
    cache.delete_memoized(filtered_out_communities, current_user)
    flash(_('Filter deleted.'))
    return redirect(url_for('user.user_settings_filters'))


@bp.route('/user/settings/block/user', methods=['GET', 'POST'])
@login_required
def user_settings_block_user():
    form = BlockUserForm()
    if form.validate_on_submit():
        username = form.username.data.strip()

        # Try to find the user - handle both local usernames and ActivityPub IDs
        user_to_block = None

        # Check if it's an ActivityPub ID (contains @ or is a URL)
        if '@' in username or username.startswith('http'):
            # Try to find or create the remote user
            user_to_block = find_actor_or_create(username)
            if user_to_block and not isinstance(user_to_block, User):
                user_to_block = None
        else:
            # Local username lookup
            user_to_block = User.query.filter(local_clause(User, username), User.deleted.is_(False)).first()

        if not user_to_block:
            flash(_('User not found: %(username)s', username=username), 'error')
            return render_template('user/block_user.html', form=form, user=current_user)

        if user_to_block.id == current_user.id:
            flash(_('You cannot block yourself.'), 'error')
            return render_template('user/block_user.html', form=form, user=current_user)

        # Check if already blocked
        existing = UserBlock.query.filter_by(blocker_id=current_user.id, blocked_id=user_to_block.id).first()
        if existing:
            flash(_('%(name)s is already blocked.', name=user_to_block.display_name()), 'warning')
        else:
            db.session.add(UserBlock(blocker_id=current_user.id, blocked_id=user_to_block.id))
            db.session.commit()
            cache.delete_memoized(blocked_users, current_user.id)
            flash(_('%(name)s has been blocked.', name=user_to_block.display_name()), 'success')

        return redirect(url_for('user.user_settings_filters'))

    return render_template('user/block_user.html', form=form, user=current_user)


@bp.route('/user/settings/block/community', methods=['GET', 'POST'])
@login_required
def user_settings_block_community():
    form = BlockCommunityForm()
    if form.validate_on_submit():
        community_name = form.community_name.data.strip()

        # Try to find the community
        community_to_block = None

        # Check if it's an ActivityPub ID (contains ! or @ or is a URL)
        if '!' in community_name or '@' in community_name or community_name.startswith('http'):
            if community_name.startswith('!') or ('@' in community_name and not community_name.startswith('http')):
                if not community_name.startswith('!'):
                    community_name = '!' + community_name
                # Will work for !comm@instance.tld as well as comm@instance.tld
                community_to_block = search_for_community(community_name, allow_fetch=False)
            else:
                # Try to find or create the remote community
                community_to_block = find_actor_or_create(community_name, create_if_not_found=False, community_only=True)
            if community_to_block and not isinstance(community_to_block, Community):
                community_to_block = None
        else:
            # Local community lookup
            community_to_block = Community.query.filter(local_clause(Community, community_name)).first()

        if not community_to_block:
            flash(_('Community not found: %(name)s', name=community_name), 'error')
            return render_template('user/block_community.html', form=form, user=current_user)

        # Check if already blocked
        existing = CommunityBlock.query.filter_by(user_id=current_user.id, community_id=community_to_block.id).first()
        if existing:
            flash(_('%(name)s is already blocked.', name=community_to_block.display_name()), 'warning')
        else:
            db.session.add(CommunityBlock(user_id=current_user.id, community_id=community_to_block.id))
            db.session.commit()
            cache.delete_memoized(blocked_communities, current_user.id)
            flash(_('Posts in %(name)s will be hidden.', name=community_to_block.display_name()), 'success')

        return redirect(url_for('user.user_settings_filters'))

    return render_template('user/block_community.html', form=form, user=current_user)


@bp.route('/user/settings/block/domain', methods=['GET', 'POST'])
@login_required
def user_settings_block_domain():
    form = BlockDomainForm()
    if form.validate_on_submit():
        domain_name = form.domain_name.data.strip().lower()

        # Remove protocol if present
        domain_name = domain_name.replace('https://', '').replace('http://', '')
        # Remove trailing slash if present, and file an IPv6 literal under the one spelling domain_from_url uses
        domain_name = canonical_host(domain_name.rstrip('/'))

        # D581: nobody blocks this instance's own domain, as app.shared.domain.block_domain refuses it
        if is_local_host(domain_name):
            flash(_('You cannot block this instance\'s own domain.'), 'error')
            return render_template('user/block_domain.html', form=form, user=current_user)

        # Find or create the domain
        domain = Domain.query.filter_by(name=domain_name).first()
        if not domain:
            domain = Domain(name=domain_name)
            db.session.add(domain)
            db.session.commit()

        # Check if already blocked
        existing = DomainBlock.query.filter_by(user_id=current_user.id, domain_id=domain.id).first()
        if existing:
            flash(_('%(name)s is already blocked.', name=domain_name), 'warning')
        else:
            db.session.add(DomainBlock(user_id=current_user.id, domain_id=domain.id))
            db.session.commit()
            cache.delete_memoized(blocked_domains, current_user.id)
            flash(_('Posts linking to %(name)s will be hidden.', name=domain_name), 'success')

        return redirect(url_for('user.user_settings_filters'))

    return render_template('user/block_domain.html', form=form, user=current_user)


@bp.route('/user/settings/block/instance', methods=['GET', 'POST'])
@login_required
def user_settings_block_instance():
    form = BlockInstanceForm()
    if form.validate_on_submit():
        instance_domain = form.instance_domain.data.strip().lower()

        # Remove protocol if present
        instance_domain = instance_domain.replace('https://', '').replace('http://', '')
        # Remove trailing slash if present
        instance_domain = instance_domain.rstrip('/')

        # Find the instance
        instance = Instance.query.filter_by(domain=instance_domain).first()
        if not instance:
            flash(_('Instance not found: %(domain)s', domain=instance_domain), 'error')
            return render_template('user/block_instance.html', form=form, user=current_user)

        # D1053. Typing the caller's own instance (their home domain's) into the box would hide every local post,
        # comment and community of that domain from them, with no obvious way back. Another hosted domain is fine.
        if instance.id == current_user.instance_id:
            flash(_('You cannot block this instance.'), 'error')
            return render_template('user/block_instance.html', form=form, user=current_user)

        # Use the existing block_remote_instance function
        try:
            block_remote_instance(instance.id, SRC_WEB)
            flash(_('Content from %(name)s will be hidden.', name=instance_domain), 'success')
        except Exception as e:
            flash(_('Error blocking instance: %(error)s', error=str(e)), 'error')

        return redirect(url_for('user.user_settings_filters'))

    return render_template('user/block_instance.html', form=form, user=current_user)


@bp.route('/user/newsletter/<int:user_id>/<token>/unsubscribe', methods=['GET', 'POST'])
def user_newsletter_unsubscribe(user_id, token):
    # A GET only asks: mail scanners follow every link in a message, and a GET that unsubscribed opted members out
    # unasked. The page's button, or a mail client's one-click POST to List-Unsubscribe (RFC 8058), unsubscribes.
    if request.method == 'GET':
        return render_template('user/email_unsubscribe_confirm.html',
                               question=_('Stop receiving the newsletter by email?'))
    user = User.query.filter(User.id == user_id, User.verification_token == token).first()
    if user:
        user.newsletter = False
        db.session.commit()
    return render_template('user/newsletter_unsubscribed.html')


@bp.route('/user/email_notifs/<int:user_id>/<token>/unsubscribe', methods=['GET', 'POST'])
def user_email_notifs_unsubscribe(user_id, token):
    if request.method == 'GET':   # only asks; see user_newsletter_unsubscribe
        return render_template('user/email_unsubscribe_confirm.html',
                               question=_('Stop receiving emails about unread notifications?'))
    user = User.query.filter(User.id == user_id, User.verification_token == token).first()
    if user:
        user.email_unread = False
        db.session.commit()
    return render_template('user/email_notifs_unsubscribed.html')


@bp.route('/bookmarks')
@login_required
def user_bookmarks():
    page = request.args.get('page', 1, type=int)
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'

    posts = Post.query.filter(Post.status > POST_STATUS_REVIEWING, visible_to_clause(Post, current_user.id)). \
        join(PostBookmark, PostBookmark.post_id == Post.id). \
        filter(PostBookmark.user_id == current_user.id)
    posts = without_local_only(posts, Post).order_by(desc(PostBookmark.created_at))   # off the onion, none of its (F6)

    posts = posts.paginate(page=page, per_page=100 if current_user.is_authenticated and not low_bandwidth else 50,
                           error_out=False)
    next_url = url_for('user.user_bookmarks', page=posts.next_num) if posts.has_next else None
    prev_url = url_for('user.user_bookmarks', page=posts.prev_num) if posts.has_prev and page != 1 else None

    # Voting history
    recently_upvoted = recently_upvoted_posts(current_user.id)
    recently_downvoted = recently_downvoted_posts(current_user.id)

    return render_template('user/bookmarks.html', title=_('Bookmarks'), posts=posts, show_post_community=True,
                           low_bandwidth=low_bandwidth, user=current_user,
                           recently_upvoted=recently_upvoted, recently_downvoted=recently_downvoted,
                           next_url=next_url, prev_url=prev_url)


@bp.route('/bookmarks/comments')
@login_required
def user_bookmarks_comments():
    page = request.args.get('page', 1, type=int)
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'

    post_replies = PostReply.query.filter(PostReply.deleted == False, visible_to_clause(PostReply, current_user.id)).join(PostReplyBookmark,
                                                                           PostReplyBookmark.post_reply_id == PostReply.id). \
        filter(PostReplyBookmark.user_id == current_user.id)
    post_replies = without_local_only(post_replies, PostReply).order_by(desc(PostReplyBookmark.created_at))   # F6

    post_replies = post_replies.paginate(page=page,
                                         per_page=100 if current_user.is_authenticated and not low_bandwidth else 50,
                                         error_out=False)
    next_url = url_for('user.user_bookmarks_comments', page=post_replies.next_num) if post_replies.has_next else None
    prev_url = url_for('user.user_bookmarks_comments',
                       page=post_replies.prev_num) if post_replies.has_prev and page != 1 else None

    # Voting history
    recently_upvoted_replies = recently_upvoted_post_replies(current_user.id)
    recently_downvoted_replies = recently_downvoted_post_replies(current_user.id)

    return render_template('user/bookmarks_comments.html', title=_('Comment bookmarks'), post_replies=post_replies,
                           show_post_community=True,
                           low_bandwidth=low_bandwidth, user=current_user,
                           recently_upvoted_replies=recently_upvoted_replies,
                           recently_downvoted_replies=recently_downvoted_replies,
                           next_url=next_url, prev_url=prev_url)


# The kinds of alert, each with its partial user/alerts/_<kind>.html (fuzz-routes finding, 2026-11-13: any other name
# raised TemplateNotFound, a 500)
ALERT_KINDS = ('posts', 'comments', 'communities', 'topics', 'feeds', 'users')


@bp.route('/alerts')
@bp.route('/alerts/<type>/<filter>')
@login_required
def user_alerts(type='posts', filter='all'):
    if type not in ALERT_KINDS:   # the template includes this kind's partial by name: no other names one
        abort(404)
    page = request.args.get('page', 1, type=int)
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'

    if type == 'comments':
        if filter == 'mine':
            entities = PostReply.query.filter_by(deleted=False, user_id=current_user.id). \
                join(NotificationSubscription, NotificationSubscription.entity_id == PostReply.id). \
                filter_by(type=NOTIF_REPLY, user_id=current_user.id).order_by(desc(NotificationSubscription.created_at))
        elif filter == 'others':
            entities = PostReply.query.filter(PostReply.deleted == False, PostReply.user_id != current_user.id). \
                join(NotificationSubscription, NotificationSubscription.entity_id == PostReply.id). \
                filter_by(type=NOTIF_REPLY, user_id=current_user.id).order_by(desc(NotificationSubscription.created_at))
        else:  # default to 'all' filter
            entities = PostReply.query.filter_by(deleted=False). \
                join(NotificationSubscription, NotificationSubscription.entity_id == PostReply.id). \
                filter_by(type=NOTIF_REPLY, user_id=current_user.id).order_by(desc(NotificationSubscription.created_at))
        entities = entities.filter(visible_to_clause(PostReply, current_user.id))
        title = _('Reply Alerts')

    elif type == 'communities':
        if filter == 'mine':
            entities = Community.query. \
                join(CommunityMember, CommunityMember.community_id == Community.id). \
                filter_by(user_id=current_user.id, is_moderator=True). \
                join(NotificationSubscription, NotificationSubscription.entity_id == CommunityMember.community_id). \
                filter_by(type=NOTIF_COMMUNITY, user_id=current_user.id).order_by(
                desc(NotificationSubscription.created_at))
        elif filter == 'others':
            entities = Community.query. \
                join(CommunityMember, CommunityMember.community_id == Community.id). \
                filter_by(user_id=current_user.id, is_moderator=False). \
                join(NotificationSubscription, NotificationSubscription.entity_id == CommunityMember.community_id). \
                filter_by(type=NOTIF_COMMUNITY, user_id=current_user.id).order_by(
                desc(NotificationSubscription.created_at))
        else:  # default to 'all' filter
            entities = Community.query. \
                join(NotificationSubscription, NotificationSubscription.entity_id == Community.id). \
                filter_by(type=NOTIF_COMMUNITY, user_id=current_user.id).order_by(
                desc(NotificationSubscription.created_at))
        title = _('Community Alerts')

    elif type == 'topics':
        # ignore filter
        entities = Topic.query.join(NotificationSubscription, NotificationSubscription.entity_id == Topic.id). \
            filter_by(type=NOTIF_TOPIC, user_id=current_user.id).order_by(desc(NotificationSubscription.created_at))
        title = _('Topic Alerts')

    elif type == 'feeds':
        # ignore filter
        entities = Feed.query.join(NotificationSubscription, NotificationSubscription.entity_id == Feed.id). \
            filter_by(type=NOTIF_FEED, user_id=current_user.id).filter(feeds_shown_here_clause()). \
            filter(feed_open_to_clause(current_user.id)). \
            order_by(desc(NotificationSubscription.created_at))
        title = _('Feed Alerts')

    elif type == 'users':
        # ignore filter
        entities = User.query.filter_by(deleted=False). \
            join(NotificationSubscription, NotificationSubscription.entity_id == User.id). \
            filter_by(type=NOTIF_USER, user_id=current_user.id). \
            order_by(desc(NotificationSubscription.created_at))
        title = _('User Alerts')

    else:  # default to 'posts' type
        if filter == 'mine':
            entities = Post.query.filter_by(deleted=False, user_id=current_user.id). \
                join(NotificationSubscription, NotificationSubscription.entity_id == Post.id). \
                filter_by(type=NOTIF_POST, user_id=current_user.id).order_by(desc(NotificationSubscription.created_at))
        elif filter == 'others':
            entities = Post.query.filter(Post.deleted == False, Post.status > POST_STATUS_REVIEWING,
                                         Post.user_id != current_user.id). \
                join(NotificationSubscription, NotificationSubscription.entity_id == Post.id). \
                filter_by(type=NOTIF_POST, user_id=current_user.id).order_by(desc(NotificationSubscription.created_at))
        else:  # default to 'all' filter
            entities = Post.query.filter_by(deleted=False). \
                join(NotificationSubscription, NotificationSubscription.entity_id == Post.id). \
                filter_by(type=NOTIF_POST, user_id=current_user.id).order_by(desc(NotificationSubscription.created_at))
        entities = entities.filter(visible_to_clause(Post, current_user.id))
        title = _('Post Alerts')

    entities = entities.paginate(page=page, per_page=100 if not low_bandwidth else 50, error_out=False)
    next_url = url_for('user.user_alerts', page=entities.next_num, type=type,
                       filter=filter) if entities.has_next else None
    prev_url = url_for('user.user_alerts', page=entities.prev_num, type=type,
                       filter=filter) if entities.has_prev and page != 1 else None

    return render_template('user/alerts.html', title=title, entities=entities,
                           low_bandwidth=low_bandwidth, user=current_user, type=type, filter=filter,
                           next_url=next_url, prev_url=prev_url)


@bp.route('/scheduled_posts')
@login_required
def user_scheduled_posts(type='posts', filter='all'):
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'
    entities = Post.query.filter(Post.deleted == False, Post.status == POST_STATUS_SCHEDULED, Post.user_id == current_user.id).order_by(Post.scheduled_for).all()
    title = _('Scheduled posts')

    return render_template('user/scheduled_posts.html', title=title, entities=entities,
                           low_bandwidth=low_bandwidth, user=current_user, site=g.site,
                           )


@bp.route('/hidden_posts')
@login_required
def user_hidden_posts():
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'
    page = request.args.get('page', 1, type=int)
    title = _('Hidden posts')
    post_ids = db.session.execute(text('SELECT hidden_post_id FROM "hidden_posts" WHERE user_id = :user_id'),
                               {"user_id": current_user.id}).all()
    post_ids = [post_id[0] for post_id in post_ids]
    posts = Post.query.filter(Post.id.in_(post_ids), visible_to_clause(Post, current_user.id))

    posts = posts.paginate(page=page, per_page=100, error_out=False)
    next_url = url_for('user.user_hidden_posts', page=posts.next_num) if posts.has_next else None
    prev_url = url_for('user.user_hidden_posts', page=posts.prev_num) if posts.has_prev and page != 1 else None

    return render_template('user/hidden_posts.html', title=title, posts=posts, low_bandwidth=low_bandwidth,
                           user=current_user, site=g.site, next_url=next_url, prev_url=prev_url)


@bp.route('/u/<actor>/fediverse_redirect', methods=['GET', 'POST'])
def fediverse_redirect(actor):
    actor = actor.strip()
    user = User.query.filter(local_clause(User, actor), User.deleted.is_(False)).first()

    # D1065. Neither `user is None` nor a remote account returned anything, so
    # both answered `TypeError: The view function for
    # 'user.fediverse_redirect' did not return a valid response` -- a 500
    # where a 404 was meant. D1012's shape, fourth instance in this campaign
    # and the second in this module after D1019. The page exists to send a
    # visitor to the instance that hosts the account, so a remote one has
    # nowhere to send them.
    if user is None or not user.is_local() or hidden_here(user):
        abort(404)   # nor, to a logged-out visitor, a local-only account (as its profile)

    if user and user.is_local():
        form = RemoteFollowForm()
        if form.validate_on_submit():
            redirect_url = ''
            if form.instance_type.data == 'mastodon':
                redirect_url = f'https://{form.instance_url.data}/@{user.user_name}@{current_app.config["SERVER_NAME"]}'
            elif form.instance_type.data == 'lemmy':
                flash(_("Lemmy can't follow profiles, sorry"), 'error')
                return render_template('user/fediverse_redirect.html', form=form, user=user, send_to='',
                                       current_app=current_app)
            elif form.instance_type.data == 'friendica':
                redirect_url = f'https://{form.instance_url.data}/search?q={user.user_name}@{current_app.config["SERVER_NAME"]}'
            elif form.instance_type.data == 'hubzilla':
                redirect_url = f'https://{form.instance_url.data}/search?q={user.user_name}@{current_app.config["SERVER_NAME"]}'
            elif form.instance_type.data == 'pixelfed':
                redirect_url = f'https://{form.instance_url.data}/i/results?q={user.user_name}@{current_app.config["SERVER_NAME"]}'

            resp = make_response(redirect(redirect_url))
            resp.set_cookie('remote_instance_url', form.instance_url.data,
                            expires=datetime(year=2099, month=12, day=30))
            return resp
        else:
            send_to = ''
            if request.cookies.get('remote_instance_url'):
                send_to = request.cookies.get('remote_instance_url')
                form.instance_url.data = send_to
            return render_template('user/fediverse_redirect.html', form=form, user=user, send_to=send_to,
                                   current_app=current_app)


@bp.route('/read-posts')
@bp.route('/read-posts/<sort>', methods=['GET', 'POST'])
@login_required
def user_read_posts(sort=None):
    if sort is None:
        sort = current_user.default_sort if current_user.is_authenticated else 'hot'
    page = request.args.get('page', 1, type=int)
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'

    posts = without_local_only(Post.query.filter(Post.deleted == False, Post.status > POST_STATUS_REVIEWING,
                                                 visible_to_clause(Post, current_user.id)), Post)   # F6

    if current_user.ignore_bots == 1:
        posts = posts.filter(Post.from_bot == False)
    if current_user.ignore_reposters == 1:
        posts = posts.filter(Post.from_reposter == False)
    if current_user.hide_nsfl == 1:
        posts = posts.filter(Post.nsfl == False)
    if current_user.hide_nsfw == 1:
        posts = posts.filter(Post.nsfw == False)

    # get the list of post.ids that the
    # current_user has already read/voted on
    posts = posts.join(read_posts, read_posts.c.read_post_id == Post.id).filter(read_posts.c.user_id == current_user.id)

    # sort the posts
    if sort == 'hot':
        posts = posts.order_by(desc(Post.sticky)).order_by(desc(Post.ranking)).order_by(desc(Post.posted_at))
    elif sort == 'top':
        posts = posts.filter(Post.posted_at > utcnow() - timedelta(days=7)).order_by(desc(Post.sticky)).order_by(
            desc(Post.up_votes - Post.down_votes))
    elif sort == 'new':
        posts = posts.order_by(desc(Post.posted_at))
    elif sort == 'oldest' or sort == 'old':
        # D1076. This arm was `'oldest'` only, and the page's own nav links
        # `/read-posts/oldest` -- but `sort` DEFAULTS to
        # `current_user.default_sort`, and that setting's choices call the same
        # order `'old'` (`SettingsForm.sorts`, and every other listing in the
        # application). So an account whose default sort is "Old" opened
        # /read-posts and matched no arm at all: the list came back in whatever
        # order the database chose, with no `order_by`. Both spellings are
        # accepted rather than one renamed, because the nav's links are the
        # ones already in people's history.
        posts = posts.order_by(asc(Post.posted_at))
    elif sort == 'active':
        posts = posts.order_by(desc(Post.sticky)).order_by(desc(Post.last_active))

    posts = posts.paginate(page=page, per_page=100 if current_user.is_authenticated and not low_bandwidth else 50,
                           error_out=False)
    next_url = url_for('user.user_read_posts', page=posts.next_num) if posts.has_next else None
    prev_url = url_for('user.user_read_posts', page=posts.prev_num) if posts.has_prev and page != 1 else None

    return render_template('user/read_posts.html', title=_('Read posts'), posts=posts, show_post_community=True,
                           sort=sort, low_bandwidth=low_bandwidth, user=current_user,
                           next_url=next_url, prev_url=prev_url)


@bp.route('/read-posts/delete', methods=['POST'])
@login_required
def user_read_posts_delete():
    db.session.execute(text('DELETE FROM "read_posts" WHERE user_id = :user_id'), {'user_id': current_user.id})
    db.session.commit()
    flash(_('Reading history has been deleted'))
    return redirect(url_for('user.user_read_posts'))


@bp.route('/u/<actor>/note', methods=['GET', 'POST'])
@login_required
def edit_user_note(actor):
    actor = actor.strip()
    # D1066. `safe_redirect_target` REPLACES an unsafe candidate with the
    # default rather than returning it, so the `if return_to.startswith('http'):
    # abort(401)` that used to sit here could never fire -- the only values it
    # can see are '' or a relative path this instance produced. Removed rather
    # than left: a dead check reads as the protection, and the replacement IS
    # the protection. The D983 precedent.
    return_to = safe_redirect_target(request.args.get('return_to', '').strip(), '')
    user: User = User.query.filter(named_by_actor(User, actor), User.deleted.is_(False)).first()
    if user is None:
        abort(404)
    form = UserNoteForm()
    if form.validate_on_submit() and not current_user.banned:
        text = form.note.data.strip()
        if form.apply_all.data:
            for u in User.query.filter(User.user_name == user.user_name).all():
                insert_or_update_user_note(text, u)
        else:
            insert_or_update_user_note(text, user)
        cache.delete_memoized(alpha_views.user_view)
        cache.delete_memoized(user_notes, current_user.id)

        flash(_('Your changes have been saved.'), 'success')
        if return_to:
            return redirect(return_to)
        else:
            return redirect(f'/u/{actor}')

    elif request.method == 'GET':
        if User.query.filter(User.user_name == user.user_name).count() == 1:
            form.apply_all.render_kw = {'class': 'hide_field'}
        form.note.data = user.get_note(current_user)

    return render_template('user/edit_note.html', title=_('Edit note'), form=form, user=user, return_to=return_to)


@bp.route('/user/<int:user_id>/preview')
@login_required_if_private_instance
def user_preview(user_id):
    user = db.session.get(User, user_id) or abort(404)
    return_to = request.args.get('return_to')
    if (user.deleted or user.banned) and current_user.is_anonymous:
        abort(404)
    if hidden_here(user):
        abort(404)   # as the profile: a logged-out visitor never sees a local-only account
    return render_template('user/user_preview.html', user=user, return_to=return_to)


def return_to_or_401(actor: str) -> str:
    r"""`?return_to=` for the follow / unfollow / bot-challenge routes.

    Two rules, in THIS ORDER, and the order is the whole point.

    1. An ABSOLUTE url -- anything starting `http` -- is REFUSED with 401 rather
       than redirected to. Pre-existing rule, and it must see the RAW value.
       Running the origin check first replaces an off-origin absolute with the
       fallback, so the 401 never fires for the case it was written for, and
       fires only for legitimate same-origin absolutes -- the guard inverted.
       This branch did exactly that and no test noticed, because they all
       asserted "does not go off-site", which a silent fallback satisfies.
       tests/test_redirect_targets.py::TestReturnToAbsoluteUrlsAre401 asserts
       the status code now.
    2. Everything else goes through the origin check, because
       `startswith('http')` says nothing about `///evil.example`,
       `/\evil.example` or `\\evil.example` -- all of which a browser reads as
       an authority and navigates off-origin.

    Note the asymmetry that rule 1 creates and rule 2 does not: an absolute url
    is refused EVEN WHEN IT IS OUR OWN HOST. That is the pre-existing behaviour
    and it is preserved deliberately rather than tidied into an origin test,
    which would be a behaviour change wearing a cleanup's clothes.
    """
    candidate = request.args.get('return_to', f'/u/{actor}').strip()
    if candidate.startswith('http'):
        abort(401)
    return safe_redirect_target(candidate, f'/u/{actor}')


@bp.route('/u/<actor>/follow', methods=['POST'])
@login_required
def user_follow(actor):
    actor = actor.strip()
    return_to = return_to_or_401(actor)
    user: User = User.query.filter(named_by_actor(User, actor), User.deleted.is_(False)).first()
    if user is None:
        abort(404)
    if refuses_remote_contact(current_user, user):   # spec 3.4: said here, not left pending forever
        if request.headers.get('HX-Request') == 'true':
            return Markup('<div class="ms-auto">{}</div>').format(remote_contact_refusal_message())
        flash(remote_contact_refusal_message(), 'error')
        return redirect(return_to)

    shared_user.follow_user(user.id, src=SRC_WEB)

    if request.headers.get('HX-Request') == 'true':
        if user.ap_manually_approves_followers:
            return '<div class="ms-auto">' + _('Requested') + '</div>'
        else:
            return '<div class="ms-auto">' + _('Done') + '</div>'
    else:
        flash(_('Follow request sent.'), 'success')
        return redirect(return_to)


@bp.route('/u/<actor>/unfollow', methods=['POST'])
@login_required
def user_unfollow(actor):
    actor = actor.strip()
    return_to = return_to_or_401(actor)
    user: User = User.query.filter(named_by_actor(User, actor), User.deleted.is_(False)).first()
    if user is None:
        abort(404)

    shared_user.unfollow_user(user.id, src=SRC_WEB)

    if request.headers.get('HX-Request') == 'true':
        return '<div class="ms-auto">' + _('Done') + '</div>'
    else:
        flash(_('Unfollowed.'), 'success')
        return redirect(return_to)


@bp.route('/u/<actor>/bot_challenge', methods=['POST'])
@permission_required('change instance settings')
def user_bot_challenge(actor):
    actor = actor.strip()
    return_to = return_to_or_401(actor)
    user: User = User.query.filter(named_by_actor(User, actor), User.deleted.is_(False)).first()
    if user is None:
        abort(404)

    shared_user.bot_challenge_user(user.id, src=SRC_WEB)

    flash(_('A message was sent to them. If they do not respond within 48 hours their account will be flagged as a resposter.'), 'success')
    if request.headers.get('HX-Request') == 'true':
        return '<div class="ms-auto">' + _('Done') + '</div>'
    else:
        return redirect(return_to)


@bp.route('/user/lookup/<person>/<domain>')
def lookup(person, domain):
    hosted = domain_for_host(domain)
    if hosted is not None:   # one of ours: that domain's own account, named as a path names it here, or nobody
        user = User.query.filter(local_named(User, person, hosted)).first() or abort(404)
        return redirect('/u/' + path_name(person, user.site_domain_id))

    exists = User.query.filter_by(user_name=person, ap_domain=domain).first()
    if exists:
        return redirect('/u/' + person + '@' + domain)
    else:
        address = '@' + person + '@' + domain
        if current_user.is_authenticated:
            new_person = None

            try:
                new_person = search_for_user(address)
            except Exception as e:
                if 'is blocked.' in str(e):
                    flash(_('Sorry, that instance is blocked, check https://gui.fediseer.com/ for reasons.'), 'warning')
            if not new_person or new_person.banned:
                flash(_('That person could not be retrieved or is banned from %(site)s.', site=current_branding().name), 'warning')
                # send them back where they came from
                return back('/')

            return redirect('/u/' + new_person.ap_id)
        else:
            # send them back where they came from
            flash(_('Searching for remote people requires login'), 'error')
            return back('/')


# ----- user feed related routes

@bp.route('/u/<actor>/myfeeds', methods=['GET'])
@login_required
def user_myfeeds(actor):
    # this will show a user's personal feeds
    # only the ones this storefront shows: an onion account's onion feeds are listed on the onion only (task 7)
    current_user_feeds = Feed.query.filter_by(user_id=current_user.id).filter(feeds_shown_here_clause())
    user_has_feeds = current_user_feeds.first() is not None

    # this is for feeds the user is subscribed to
    subscribed = Feed.query.join(FeedMember, Feed.id == FeedMember.feed_id).filter(
        FeedMember.user_id == current_user.id, feeds_shown_here_clause())
    user_has_feed_subscriptions = subscribed.first() is not None
    subbed_feeds = subscribed.filter(FeedMember.is_owner.is_(False))

    return render_template('user/user_feeds.html', user_has_feeds=user_has_feeds, user_feeds_list=current_user_feeds,
                           user_has_feed_subscriptions=user_has_feed_subscriptions,
                           subbed_feeds=subbed_feeds,
                           )


@bp.route('/u/<actor>/feeds', methods=['GET'])
@login_required_if_private_instance
def user_feeds(actor):
    # this will show a specific user's public feeds
    user_has_public_feeds = False

    actor = actor.strip()
    user = user_for_actor(actor)

    if user is None or hidden_here(user):
        abort(404)   # as the profile: a logged-out visitor never sees a local-only account

    # find all user feeds marked as public
    user_public_feeds = Feed.query.filter_by(public=True).filter_by(user_id=user.id).filter(
        feeds_shown_here_clause()).all()   # never one hidden here (task 7)

    if len(user_public_feeds) > 0:
        user_has_public_feeds = True

    return render_template('user/user_public_feeds.html', user_has_public_feeds=user_has_public_feeds,
                           creator_name=user.user_name, user_feeds_list=user_public_feeds
                           )


# RSS feed of the community
@bp.route('/u/<actor>/feed', methods=['GET'])
@refuse_if_private_instance
@cache.cached(timeout=600, make_cache_key=storefront_query_cache_key)   # ?token= decides what is listed
@as_rss_reader
def show_profile_rss(actor):
    actor = actor.strip()
    user = user_for_actor(actor)

    # D1056. The lookup filters `banned` but NOT `deleted`, so a deleted
    # account's posts were still syndicated here while `show_profile`
    # refuses the profile page itself. Measured: the post was listed.
    if user is None or user.deleted:
        abort(404)

    if hidden_here(user, local_only_visible_rss()):
        abort(404)   # as the profile: a logged-out reader never sees a local-only account
    # If nothing has changed since their last visit, return HTTP 304
    current_etag = f"{user.id}_{etag_stamp(user.last_seen)}"
    if request_etag_matches(current_etag):
        return return_304(current_etag, 'application/rss+xml')

    limit = request.args.get('limit', 20, int)
    limit = max(min(limit, 100), 0)
    # D1057. `user.posts` is every post the account has made, whatever
    # community it is in -- so a post in a PRIVATE community appeared in
    # the author's public RSS feed. `show_community_rss` refuses a private
    # community outright (D1013); this route never looked at the community
    # at all. Measured: `PROBE x2 private post listed: True`. Posts in a
    # banned community go with them, for the same reason that route
    # answers 404 for one.
    posts = user.posts.join(Community, Post.community_id == Community.id). \
        filter(Community.private == False, Community.banned == False). \
        filter(Post.from_bot == False, Post.deleted == False, Post.visibility.in_(OPEN_VISIBILITIES),
               Post.status > POST_STATUS_REVIEWING)
    # a feed has no viewer: the person's community posts only when they show them (spec 2026-11-26-profile-privacy)
    if (hidden := profile_privacy.hidden_posts_clause(user, None)) is not None:
        posts = posts.filter(hidden)
    posts = without_local_only(posts, Post, visible=local_only_visible_rss()).order_by(desc(Post.created_at)).\
        limit(limit).all()

    server_url = storefront_url()
    description = shorten_string(user.about, 150) if user.about else ' '
    image = user.avatar_image() if user.avatar_id \
                                    else f"{server_url}/static/images/apple-touch-icon.png"
    feed = RSSFeed(title = f'{user.display_name()} on {domain_site_name(current_storefront(), g.site)}',
                   link = f"{server_url}/u/{actor}",
                   description = description,
                   logo = image,
                   self_link = f"{server_url}/u/{actor}/feed"
                 )

    response = make_response(feed.create_feed(posts, server_url))
    response.headers.set('Content-Type', 'application/rss+xml')
    response.headers.add_header('ETag', quoted_etag(f"{user.id}_{etag_stamp(user.last_seen)}"))
    response.headers.add_header('Cache-Control', f'public, max-age={calculate_rss_cache_timeout(posts)}')
    return response


@bp.route('/user/files', methods=['GET', 'POST'])
@login_required
def user_files():
    page = request.args.get('page', 1, type=int)
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'

    total_size = 0
    file_size_dict = defaultdict(int)
    file_sizes = db.session.execute(text('SELECT file_id, size FROM "user_file" WHERE user_id = :user_id'),
                                    {'user_id': current_user.id}).all()
    for fs in file_sizes:
        total_size += fs[1]
        file_size_dict[fs[0]] = fs[1]

    files = File.query.join(user_file).filter(user_file.c.file_id == File.id, user_file.c.user_id == current_user.id)

    files = files.paginate(page=page, per_page=100, error_out=False)
    next_url = url_for('user.user_files', page=files.next_num) if files.has_next else None
    prev_url = url_for('user.user_files', page=files.prev_num) if files.has_prev and page != 1 else None

    return render_template('user/files.html', title=_('Files'), files=files, file_sizes=file_size_dict,
                           total_size=total_size, max_size=current_app.config['FILE_UPLOAD_QUOTA'],
                           low_bandwidth=low_bandwidth, user=current_user,
                           next_url=next_url, prev_url=prev_url)


@bp.route('/user/files/delete/<int:file_id>', methods=['GET', 'POST'])
@login_required
def user_file_delete(file_id):
    file = db.session.get(File, file_id) or abort(404)

    # D1071. The confirmation page renders `<img src="{{ file.source_url }}">`
    # for whatever id is in the URL, and nothing tied the file to the caller --
    # so walking the ids disclosed the URL of EVERY uploaded file on the
    # instance, including ones an account uploaded and never posted. Measured
    # from an unrelated account: `PROBE aa1 status: 200 url leaked: True`.
    # `process_file_delete` scopes its DELETE by user (app/shared/upload.py:128),
    # so the deletion was never the hole; the page was.
    owns_it = db.session.execute(
        text('SELECT 1 FROM "user_file" WHERE file_id = :file_id AND user_id = :user_id'),
        {'file_id': file.id, 'user_id': current_user.id}).first()
    if not owns_it:
        abort(403)

    form = DeleteFileForm()
    if form.validate_on_submit():
        process_file_delete(file.source_url, current_user.id)
        return redirect(safe_redirect_target(form.referrer.data, url_for('user.user_files')))

    form.referrer.data = referrer(url_for('user.user_files'))

    return render_template('user/file_delete.html', form=form, file=file, user=current_user)


@bp.route('/user/files/upload', methods=['GET', 'POST'])
@login_required
def user_file_upload():
    form = UploadFileForm()

    # D1060. The quota was checked ONLY on the render path, below, after the
    # POST had already stored everything and returned a redirect -- so the
    # message it flashes was a notification that the limit had been passed,
    # not a refusal. Measured: an account already over quota uploaded two more
    # files and got a 302. `process_upload` has no quota check of its own
    # (app/shared/upload.py), so this is the only place one can live.
    used = db.session.execute(text('SELECT COALESCE(SUM(size), 0) FROM "user_file" WHERE user_id = :user_id'),
                              {'user_id': current_user.id}).scalar()
    over_quota = used > current_app.config['FILE_UPLOAD_QUOTA']

    if form.validate_on_submit():
        if over_quota:
            flash(_('You have exceeded your storage quota.'), 'error')
            return redirect(safe_redirect_target(form.referrer.data, url_for('user.user_files')))

        urls_text = (form.urls.data or '').strip()   # None when a post leaves the field out
        if urls_text != '':
            urls = urls_text.split('\n')
            # D1062. One submission could add a File row per line, and the box
            # holds 10,000 characters -- roughly a thousand rows, recorded with size 0
            # and never fetched to be measured (D1061, owner ruling: no quota is
            # enforced). D993's family again: a list from a form with no cap on its length.
            urls = urls[:FILE_URLS_PER_UPLOAD]
            for url in urls:
                if url and url.strip() != '':
                    file = File(source_url=url)
                    db.session.add(file)
                    db.session.commit()
                    db.session.execute(
                        text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:file_id, :user_id, :size)'),
                        {'file_id': file.id, 'user_id': current_user.id, 'size': 0})
                    db.session.commit()

        for field in (form.file1, form.file2, form.file3, form.file4, form.file5,
                      form.file6, form.file7, form.file8, form.file9, form.file10):
            if field.data:
                try:
                    process_upload(field.data, user=current_user)
                except Exception as e:
                    # A file process_upload will not store was a 500 here; the rest of the form still counts.
                    if not is_refused_upload(e):
                        raise
                    flash(_('%(name)s was not uploaded: it is not an image of a type this site accepts.',
                            name=field.data.filename), 'error')

        return redirect(safe_redirect_target(form.referrer.data, url_for('user.user_files')))

    if over_quota:
        # The same condition the POST arm now refuses on. The `_()` call here
        # used to read `_('...', 'error')`, which passes the category as a
        # gettext ARGUMENT rather than to flash, so the message was never
        # styled as an error.
        flash(_('You have exceeded your storage quota.'), 'error')
        return redirect(referrer())

    form.referrer.data = referrer(url_for('user.user_files'))

    return render_template('user/file_upload.html', form=form, user=current_user)


@bp.route('/user/follow_requests', methods=['GET'])
@login_required
def user_follow_requests():
    return render_template('user/follow_requests.html', title=_('Follow requests'),
                           follow_requests=shared_user.follow_requests_of(current_user), user=current_user)


@bp.route('/user/follow_request/<int:user_id>/accept', methods=['POST'])
@fragment_or_back('/user/follow_requests')   # modern UI: a plain form POST goes back to the list
@login_required
def user_follow_request_accept(user_id):
    shared_user.answer_follow_request(current_user, user_id, True)
    return _('Done')


@bp.route('/user/follow_request/<int:user_id>/reject', methods=['POST'])
@fragment_or_back('/user/follow_requests')   # modern UI: a plain form POST goes back to the list
@login_required
def user_follow_request_reject(user_id):
    shared_user.answer_follow_request(current_user, user_id, False)
    return _('Done')


@bp.route('/user/<int:user_id>/<any(endorse, unendorse):action>', methods=['POST'])
@login_required
def user_endorse(user_id, action):
    """R7 on the web: feature an account one follows on one's profile, or stop (app.shared.featured, as Mastodon's
    endorse). An account nobody holds, banned, deleted or hidden here is 404."""
    target = db.session.get(User, user_id)
    if target is None or target.banned or target.deleted or hidden_here(target):
        abort(404)
    if action == 'unendorse':
        featured.unendorse(current_user.id, target.id)
    else:
        try:
            featured.endorse(current_user, target)
        except Exception as refusal:
            flash({'not_following': _('Follow them first: you may feature only an account you follow.'),
                   'cannot_endorse_self': _('You cannot feature yourself.')}.get(
                str(refusal), _('You already feature as many accounts as you may.')), 'warning')
    return redirect(f'/u/{target.link()}')


@bp.route('/user/follower/<int:user_id>/remove', methods=['POST'])
@login_required
def user_follower_remove(user_id):
    """R3: a follower removed from one's own profile's followers tab (app.shared.user.remove_follower, as Mastodon's
    remove_from_followers)."""
    if shared_user.remove_follower(current_user, user_id):
        flash(_('Removed from your followers.'))
    return redirect(f'/u/{current_user.link()}')


def _add_months(when, months):
    """`when` moved on by `months` calendar months, the day clamped to the target month's length: 31 October plus
    one month is 30 November. Only the month number used to change, which asked for 31 November and raised."""
    month_index = when.month - 1 + months
    year, month = when.year + month_index // 12, month_index % 12 + 1
    return when.replace(year=year, month=month, day=min(when.day, calendar.monthrange(year, month)[1]))


def _calculate_future_date(restriction_setting):
    """Calculate future date based on restriction setting"""
    current_date = datetime.now()
    if restriction_setting == '1day':
        return current_date + timedelta(days=1)
    elif restriction_setting == '1month':
        return _add_months(current_date, 1)
    elif restriction_setting == '2months':
        return _add_months(current_date, 2)
    else:
        return current_date
