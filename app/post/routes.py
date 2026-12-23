from __future__ import annotations

import math
import re
from collections import namedtuple, defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from random import randint

from flask import redirect, url_for, flash, current_app, abort, request, g, make_response, jsonify
from werkzeug.exceptions import HTTPException
from flask_babel import _, force_locale, gettext
from flask_login import current_user
import app.shared.community_flair as shared_flair
from app.federation_urls import activity_id, domain_site_name, object_base, owner_base
from app.onion import apply_audit, stamp_activity
from app.onion_account import audit_ip
from furl import furl
from sqlalchemy import text, desc, Integer, case
from sqlalchemy.orm.exc import NoResultFound
from ics import Calendar, DisplayAlarm
import ics
from markupsafe import escape, Markup
from flask_wtf.csrf import generate_csrf
from urllib.parse import urlencode
from slugify import slugify
from wtforms.fields import Label

from app import constants
from app.extensions import db, cache, limiter, get_locale
from app.branding import current_branding
from app.activitypub.signature import default_context, send_post_request
from app.activitypub.util import update_post_from_activity
from app.shared.post_notices import notify_about_post
from app.community.forms import CreateLinkForm, CreateDiscussionForm, CreateVideoForm, CreatePollForm, EditImageForm, \
    CreateEventForm, CreateGalleryForm, gallery_form_pictures
from app.community.util import hashtags_used_in_community, search_for_community, send_to_remote_instance
from app.shared.post_fields import flair_from_form
from app.constants import MICROBLOGS_COMMUNITY_NAME, NOTIF_REPORT, NOTIF_REPORT_ESCALATION, POST_STATUS_SCHEDULED, POST_STATUS_PUBLISHED, \
    POST_STATUS_REVIEWING, POST_TYPE_EVENT, NOTIF_MENTION, NOTIF_ANSWER, SRC_API, POST_TYPE_GALLERY, AP_FETCH_ACCEPT
from app.constants import SUBSCRIPTION_OWNER, SUBSCRIPTION_MODERATOR, POST_TYPE_LINK, \
    POST_TYPE_IMAGE, \
    POST_TYPE_ARTICLE, POST_TYPE_VIDEO, POST_TYPE_POLL, SRC_WEB, VISIBILITY_FOLLOWERS, VISIBILITY_UNLISTED
from app.inoculation import inoculation
from app.models import Post, PostReply, PostReplyValidationError, \
    PostReplyVote, PostVote, Notification, utcnow, UserBlock, DomainBlock, Report, Site, Community, \
    Topic, User, Instance, UserFollower, Poll, PollChoice, PollChoiceVote, PostBookmark, \
    PostReplyBookmark, CommunityBlock, File, CommunityFlair, UserFlair, BlockedImage, CommunityBan, Language, Event, \
    Reminder, Emoji, post_file
from app.local_only import without_local_only, without_local_only_actors, hidden_here, shown_here
from app.post import bp
from app.visibility import can_view, is_open, post_title_for, visible_to_clause
from app.post.forms import NewReplyForm, ReportPostForm, MeaCulpaForm, CrossPostForm, ConfirmationForm, \
    ConfirmationMultiDeleteForm, EditReplyForm, FlairPostForm, DeleteConfirmationForm, NewReminderForm, \
    ShareMastodonForm, ChooseEmojiForm, MovePostForm, SiteHideForm
from app.post.util import post_replies, get_comment_branch, url_needs_archive, \
    generate_archive_link, body_has_no_archive_link, retrieve_archived_post, user_flair_on_post, user_pronouns_on_post, form_tags_string, NEEDS_LOGIN, deleted_post_state, post_refusal
from app.post.util import post_type_to_form_url_type
# The module, not the names: app.shared.post reaches this file through a blueprint
# package before they are defined (import cycle: app.shared.post)
import app.shared.post as shared_post
import app.shared.site_hidden as site_hidden
import app.shared.reply as shared_reply
from app.shared.new_content import new_reply
from app.shared.reply import make_reply, edit_reply, bookmark_reply, remove_bookmark_reply, subscribe_reply, \
    delete_reply, mod_remove_reply, vote_for_reply, lock_post_reply, report_reply, choose_answer, unchoose_answer, \
    set_collapse_post_reply
from app.shared.site import block_remote_instance
# The module, not the names: app.shared.community reaches this file through a blueprint
# package before they are defined (import cycle: app.shared.community)
from app.shared.media import episode_form_wanted, episode_of, media_of
from app.atproto import identity as atproto_identity
from app.connections.dispatch import post_published
from app.shared.tasks import task_selector
import app.variants as variants
from app.storefront import current_storefront, storefront_url
from app.ui_actions import fragment_or_back, to_comment, to_post, to_reply
from app.emoji_favourites import favourite_emoji
from app.page_meta import page_description, post_context
from app.utils import can_moderate_at_all, etag_stamp, unfiltered_emoji, max_album_images, may_see_removed, post_labels, record_label_change, quoted_etag
from app.utils import clean_ap_url, can_moderate, is_local_microblogs, render_template, markdown_to_html, validation_required, \
    shorten_string, markdown_to_text, ap_datetime, return_304, \
    request_etag_matches, ip_address, instance_banned, \
    blocked_or_banned_instances, blocked_domains, community_moderators, show_ban_message, recently_upvoted_posts, \
    recently_downvoted_posts, recently_upvoted_post_replies, recently_downvoted_post_replies, \
    languages_for_form, add_to_modlog, blocked_communities, piefed_markdown_to_lemmy_markdown, \
    permission_required, blocked_users, get_request, is_local_image_url, is_video_url, can_upvote, can_downvote, \
    referrer, can_create_post_reply, communities_banned_from, \
    block_bots, flair_for_form, login_required_if_private_instance, retrieve_image_hash, posts_with_blocked_images, \
    possible_communities, user_notes, login_required, get_recipient_language, user_filters_posts, \
    total_comments_on_post_and_cross_posts, approval_required, libretranslate_string, \
    site_language_code, block_honey_pot, joined_communities, moderating_communities, \
    instance_sticky_posts, instance_sticky_post_ids, user_access, show_reason_why_no_federation, \
    community_membership_private, user_ip_banned, check_anoobis, safe_redirect_target, allowlist_html, first_paragraph
import dateparser
import pendulum
from sqlalchemy import or_
import app.extensions as app_pkg
from app.form_choices import select_choices

def visibility_name(post) -> str:
    """The audience of a post as the edit form tells it: visibility is chosen at creation and never edited."""
    if post.visibility == VISIBILITY_FOLLOWERS:
        name = _('Followers only')
    else:
        name = _('Unlisted') if post.visibility == VISIBILITY_UNLISTED else _('Public')
    # so is whether it federates (spec 2026-11-22-private-microblogs)
    return _('%(visibility)s, private: this server only', visibility=name) if post.local_only else name


def can_view_private(community):
    """The membership test `refuse_private_community` aborts on, as a
    predicate. Some fragments answer with their own "could not be found" body
    rather than a status code, and those need the question without the abort.
    """
    if not community.private:
        return True
    return current_user.is_authenticated and \
        community.id in community_membership_private(current_user.id)


def refuse_private_community(post):
    """D1078. `show_post` refuses a private community's post to anyone who is
    not a member (the `community_membership_private` check below). The routes
    that show the SAME content one comment at a time did not:
    `continue_discussion` rendered a private community's conversation to an
    anonymous reader. Measured:

        PROBE ae1 status: 200 | private body visible: True
        PROBE ae4 anon status: 200 | private body visible: True

    Fact 478's shape -- the same feature has two ends, and only one of them
    was guarded.
    """
    if not can_view_private(post.community):
        abort(403)


def refuse_invisible(obj):
    """Interop D7: followers-only content is 404 to anyone but the author's accepted local followers. Content hidden
    here (`hidden_here`, follow-up F6) is 404 to everyone. 404, not 403, so the response does not confirm that the
    object exists."""
    if hidden_here(obj) or not can_view(obj, current_user.get_id()):
        abort(404)


def refuse_local_only_comment(comment):
    """§3.4: a local-only comment is 404 to a reader who is not logged in, and off its own domain to everyone
    (`hidden_here`, follow-up F6), as if it did not exist. refuse_invisible would only render it as a placeholder,
    which still tells that reader it is there."""
    if hidden_here(comment):
        abort(404)


def refuse_invisible_unless_moderating(obj):
    """refuse_invisible for a moderation action (removal, restore, lock, sticky, purge, image block). D19 restricts
    seeing, not enforcement (D22): a moderator or admin of the content's community may act on a followers-only object
    they cannot view, so a report can be actioned. What the route then shows them must stay neutral."""
    if hidden_here(obj):   # no exception for a moderator or an admin (owner ruling, follow-up F6)
        abort(404)
    if current_user.is_authenticated and can_moderate_at_all(obj.community, current_user):
        return
    refuse_invisible(obj)


def refuse_invisible_ids(post_id=None, reply_id=None):
    """refuse_invisible for routes that pass a bare id on to a shared helper. An unknown id is 404 as well."""
    if post_id is not None:
        refuse_invisible(db.session.get(Post, post_id) or abort(404))
    if reply_id is not None:
        refuse_invisible(db.session.get(PostReply, reply_id) or abort(404))


def refused_media_change(post, url_field) -> bool:
    """A13.7: an edit cannot change a media post's media. `url_field` is the form's read-only URL field, or None
    for a post that has no media. A file, or a changed URL, sent anyway is refused with a message on the
    redisplayed form, and nothing is saved."""
    if url_field is None:
        return False
    if request.files.get('image_file'):
        flash(_('The file of a media post cannot be replaced.'), 'error')
        return True
    if (url_field.data or '').strip() != post.url:
        flash(_('The media of this post cannot be changed.'), 'error')
        return True
    return False


def refuse_unpublished_post(post):
    """D1084/D1089. An unpublished post is the author's alone until its time
    comes: the scheduled-posts page is scoped to `Post.user_id ==
    current_user.id` (app/user/routes.py), and the ActivityPub representation
    answers 403 for `post.status < POST_STATUS_PUBLISHED`
    (app/activitypub/routes.py). Every HTML page that shows a post has to make
    the same test, which is why this is a helper and not a fourth copy.
    Measured: `PROBE af2 scheduled status: 200 | body visible: True` on the
    post page, `PROBE ai3 embed scheduled: 200 | body: True` on the embed.
    """
    if post.status >= POST_STATUS_PUBLISHED:
        return
    if current_user.is_anonymous or not (current_user.id == post.user_id or
                                         post.community.is_moderator() or
                                         user_access('moderate all communities', current_user.get_id(), on=post)):
        abort(404)


@login_required_if_private_instance
@check_anoobis
def show_post(post_id: int, sort, low_bandwidth, autoplay):
    with limiter.limit('30/minute'):
        post = db.session.get(Post, post_id) or abort(404)
        community: Community = post.community

        deleted = deleted_post_state(post)   # the refusals themselves are post_refusal's, shared with links to a post
        if deleted == 'author':
            flash(_('This post has been deleted by the author.'), 'warning')
        elif deleted == 'staff':
            flash(_('This post has been deleted and is only visible to staff and admins.'), 'warning')

        # post_refusal answers the invisible post before the anonymous NSFW/NSFL login redirect: that redirect would
        # confirm the post exists.
        refusal = post_refusal(post)
        if refusal == NEEDS_LOGIN:
            flash(_('This post is only visible to logged in users.'))
            return redirect(url_for("auth.login", next=f"/post/{post_id}"))
        if refusal is not None:
            abort(refusal)

        # If nothing has changed since their last visit, return HTTP 304
        current_etag = f"{post.id}{sort}_{etag_stamp(post.last_active)}"
        if current_user.is_anonymous and request_etag_matches(current_etag):
            return return_304(current_etag)

        if post.mea_culpa:
            flash(_('%(name)s has indicated they made a mistake in this post.', name=post.author.user_name), 'warning')

        if post.slug and '/c/' in request.path:
            if request.path != post.slug:
                abort(404)  # post url was tampered with

        mods = community_moderators(community.id)
        is_moderator = community.is_moderator()

        if community.private_mods:
            mod_list = []
        else:
            mod_user_ids = [mod.user_id for mod in mods]
            mod_list = without_local_only_actors(User.query.filter(User.id.in_(mod_user_ids), User.deleted.is_(False)),
                                                 User).all()

        banned_from_community = False
        if current_user.is_authenticated and community.id in communities_banned_from(current_user.id):
            ban_details = CommunityBan.query.filter(CommunityBan.user_id == current_user.id,
                                                    CommunityBan.community_id == community.id).first()
            banned_from_community = True
            if ban_details:
                if ban_details.ban_until:
                    flash(_('You have been banned from this community until %(when)s.',
                            when=ban_details.ban_until.date()))
                else:
                    flash(_('You have been banned from this community.'))

        # handle top-level comments/replies
        form = NewReplyForm()
        form.language_id.choices = select_choices(languages_for_form() if current_user.is_authenticated else [])

        if post.status == POST_STATUS_SCHEDULED:
            flash(_('This post is scheduled to be published at %(when)s in %(_tz)s', when=str(post.scheduled_for), _tz=str(post.timezone)))

        if current_user.is_authenticated:
            if not post.community.is_moderator() and not post.community.is_owner() and not user_access('moderate all communities', current_user.get_id(), on=post):
                form.distinguished.render_kw = {'disabled': True}

            show_reason_why_no_federation(community.instance_id)

        if current_user.is_authenticated and current_user.verified and form.validate_on_submit() and not post.deleted:
            try:
                reply = make_reply(form, post, None, SRC_WEB)
            except Exception as ex:
                flash(_('Your reply was not accepted because %(reason)s', reason=str(ex)), 'error')
                return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post_id))

            return redirect(f'{post.slug}#comment_{reply.id}' if post.slug else url_for('activitypub.post_ap', post_id=post_id, _anchor=f'comment_{reply.id}'))
        else:
            if total_comments_on_post_and_cross_posts(post.id) < 100:   # if there are not many comments then we might as well load them with the post
                lazy_load_replies = False
                replies = post_replies(post, sort, current_user if current_user.is_authenticated else None)
                more_replies = defaultdict(list)
                if post.cross_posts:
                    cbf = communities_banned_from(current_user.get_id())
                    bc = blocked_communities(current_user.get_id())
                    bi = blocked_or_banned_instances(current_user.get_id())
                    viewer_id = current_user.id if current_user.is_authenticated else None
                    for cross_posted_post in without_local_only(Post.query.filter(Post.id.in_(post.cross_posts),
                                                                                  visible_to_clause(Post, viewer_id)),
                                                                Post):
                        if cross_posted_post.community_id not in cbf \
                                and cross_posted_post.community_id not in bc \
                                and cross_posted_post.community.instance_id not in bi:
                            cross_posted_replies = post_replies(cross_posted_post, sort,
                                                                current_user if current_user.is_authenticated else None)
                            if len(cross_posted_replies):
                                more_replies[cross_posted_post.community].extend(cross_posted_replies)
            else:
                replies = []
                more_replies = {}
                lazy_load_replies = True

            form.notify_author.data = True
            if current_user.is_authenticated:
                form.language_id.data = current_user.language_id or g.site.language_id

            # user flair
            user_flair = user_flair_on_post(post)

        og_image = post.image.source_url if post.image_id else None
        description = shorten_string(markdown_to_text(post.body), 150) if post.body else None
        # A link preview shows no more than a teaser does: a warned post's warning, and no sensitive image
        if post.content_warning:
            description = post.content_warning
        if post.content_warning or post.nsfw or post.nsfl:
            og_image = None
        # D1085: a post its author deleted keeps its comments, but its title and body are a placeholder for anyone
        # but its moderators and the admins -- here for the page title and link previews, in _post_full.html for the page
        page_title = post.title
        if post.deleted and post.deleted_by == post.user_id and not (
                is_moderator or community.is_owner() or user_access('administer all communities', current_user.get_id(), on=post)):
            page_title = _('deleted by author')
            og_image = description = None
        else:
            # Search engines want 25 characters or more: a short or missing text starts with what the post is and where
            description = page_description(description, post_context(page_title, community.title))

        # Breadcrumbs
        breadcrumbs = []
        breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
        breadcrumb.text = _('Home')
        breadcrumb.url = '/'
        breadcrumbs.append(breadcrumb)

        if community.topic_id:
            related_communities = without_local_only_actors(
                Community.query.filter_by(topic_id=community.topic_id).
                filter(Community.id != community.id, Community.banned == False), Community).order_by(Community.name)
            topics = []
            previous_topic = db.session.get(Topic, community.topic_id)
            topics.append(previous_topic)
            while previous_topic.parent_id:
                topic = db.session.get(Topic, previous_topic.parent_id)
                topics.append(topic)
                previous_topic = topic
            topics = list(reversed(topics))

            breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
            breadcrumb.text = _('Topics')
            breadcrumb.url = '/topics'
            breadcrumbs.append(breadcrumb)

            existing_url = '/topic'
            for topic in topics:
                breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
                breadcrumb.text = topic.name
                breadcrumb.url = f"{existing_url}/{topic.machine_name}"
                breadcrumbs.append(breadcrumb)
                existing_url = breadcrumb.url
        else:
            related_communities = []
            breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
            breadcrumb.text = _('Communities')
            breadcrumb.url = '/communities'
            breadcrumbs.append(breadcrumb)

        # Voting history
        if current_user.is_authenticated:
            recently_upvoted = recently_upvoted_posts(current_user.id)
            recently_downvoted = recently_downvoted_posts(current_user.id)
            recently_upvoted_replies = recently_upvoted_post_replies(current_user.id)
            recently_downvoted_replies = recently_downvoted_post_replies(current_user.id)
            reply_collapse_threshold = current_user.reply_collapse_threshold if current_user.reply_collapse_threshold else -1000
        else:
            recently_upvoted = []
            recently_downvoted = []
            recently_upvoted_replies = []
            recently_downvoted_replies = []
            reply_collapse_threshold = -10

        # fep-2345 - fediverse:creator tag. C1 item 1: every other type (image, video) federates as a plain Page
        # (post_to_page), and is named only when the author is ours.
        if post.type == POST_TYPE_ARTICLE or post.type == POST_TYPE_LINK or post.type == POST_TYPE_POLL or post.type == POST_TYPE_EVENT or post.is_microblog() or post.author.is_local():
            creator = '@' + post.author.lemmy_link()
        else:
            creator = None

        # Polls
        poll_results = False
        poll_choices = []
        poll_data = None
        poll_total_votes = 0
        has_voted = False
        if post.type == POST_TYPE_POLL:
            poll_data = db.session.get(Poll, post.id)
            if poll_data:
                poll_choices = PollChoice.query.filter_by(post_id=post.id).order_by(PollChoice.sort_order).all()
                poll_total_votes = poll_data.total_votes()
                if current_user.is_authenticated:
                    has_voted = poll_data.has_voted(current_user.id)

        # Events
        event = None
        if post.type == POST_TYPE_EVENT:
            event = Event.query.filter_by(post_id=post.id).first()

        # Archive.ph link
        archive_link = None
        if post.type == POST_TYPE_LINK and body_has_no_archive_link(post.body_html) and url_needs_archive(post.url):
            archive_link = generate_archive_link(post.url)

        # for logged in users who have the 'hide read posts' function enabled
        # mark this post as read
        if current_user.is_authenticated:
            user = current_user
            if current_user.hide_read_posts:
                # D1087. The conditional bound LOOSER than the concatenation:
                # `[post.id] + post.cross_posts if ... else []` reads as
                # `([post.id] + post.cross_posts) if ... else []`, so a post
                # with no cross-posts -- the ordinary case -- was marked read
                # with an EMPTY list and the setting did nothing at all.
                # Measured: `assert [] == [1]`.
                main_post_id = [post.id] + (post.cross_posts if post.cross_posts is not None else [])
                shared_post.mark_post_read(main_post_id, True, current_user.id)
        else:
            user = None

        # Get the language of the user being replied to
        recipient_language_id = post.language_id or post.author.language_id
        recipient_language_code = None
        recipient_language_name = None
        if recipient_language_id:
            lang = db.session.get(Language, recipient_language_id)
            if lang:
                recipient_language_code = lang.code
                recipient_language_name = lang.name

        content_filters = user_filters_posts(current_user.id) if current_user.is_authenticated else {}

        if post.archived:
            sort = 'hot'
            archived_post = retrieve_archived_post(post.archived)
            post.body_html = archived_post['body_html']     # do this last to avoid the db.session.commit() in mark_post_read(). We don't want to save data in .body_html to the DB, just have it there for display in the jinja template

        author_banned = False
        if post.author.banned or post.community_id in communities_banned_from(post.author.id):
            author_banned = True

        if not post.community.is_local():
            is_dead = post.community.instance.gone_forever
            if is_dead:
                flash(_("This instance no longer online, so posts and comments will only be visible locally"), "warning")
        else:
            is_dead = False

        ap_alternate = None if post.local_only else clean_ap_url(post.profile_id())   # 404 to every other server
        # Another server's post is noindex: its canonical names its origin, but search engines indexed the copy here
        # anyway and left this site's own pages out (owner ruling 2026-12-20).
        response = render_template('post/post.html', title=page_title, post=post, is_moderator=is_moderator,
                                   is_owner=community.is_owner(), is_dead=is_dead,
                                   community=post.community, community_flair=shared_flair.get_comm_flair_list(community),
                                   breadcrumbs=breadcrumbs, related_communities=related_communities, mods=mod_list,
                                   has_voted=has_voted, poll_results=poll_results, poll_data=poll_data,
                                   poll_choices=poll_choices, poll_total_votes=poll_total_votes,
                                   event=event, creator=creator, ap_alternate=ap_alternate,
                                   canonical=post.ap_id, form=form, replies=replies, more_replies=more_replies,
                                   bluesky_offer=atproto_identity.offer(current_user, post),
                                   user_flair=user_flair, lazy_load_replies=lazy_load_replies,
                                   THREAD_CUTOFF_DEPTH=constants.THREAD_CUTOFF_DEPTH,
                                   description=description, og_image=og_image, sort=sort,
                                   show_deleted=may_see_removed(post, current_user.get_id()),
                                   autoplay=autoplay, archive_link=archive_link,
                                   noindex=not post.author.indexable or not post.is_local(), preconnect=post.url if post.url else None,
                                   recently_upvoted=recently_upvoted, recently_downvoted=recently_downvoted,
                                   tags=hashtags_used_in_community(post.community_id, content_filters),
                                   recently_upvoted_replies=recently_upvoted_replies,
                                   recently_downvoted_replies=recently_downvoted_replies,
                                   reply_collapse_threshold=reply_collapse_threshold,
                                   etag=f"{post.id}{sort}_{etag_stamp(post.last_active)}",
                                   markdown_editor=current_user.is_authenticated and current_user.markdown_editor,
                                   can_upvote_here=can_upvote(user, community) and post.archived is None,
                                   can_downvote_here=can_downvote(user, community) and post.archived is None,
                                   disable_voting=post.archived is not None,
                                   user_notes=user_notes(current_user.get_id()),
                                   banned_from_community=banned_from_community,
                                   low_bandwidth=low_bandwidth,
                                   inoculation=inoculation[randint(0, len(inoculation) - 1)] if g.site.show_inoculation_block else None,
                                   recipient_language_id=recipient_language_id,
                                   recipient_language_code=recipient_language_code,
                                   recipient_language_name=recipient_language_name,
                                   author_banned=author_banned,
                                   user_pronouns=user_pronouns_on_post(post),
                                   hide_community_actions = community.name == MICROBLOGS_COMMUNITY_NAME,
                                   )
        # D1086. `Headers.set` REPLACES every existing value for the name, so
        # the second of these two calls deleted the first: the page advertised
        # its oembed alternate and NOT its ActivityPub one, and a client
        # discovering the object from the HTML had nothing to follow.
        # Measured: `PROBE ah1 Link headers:` one oembed link and the site's
        # rsl licence, which survives only because `after_request` uses `add`.
        response.headers.add('Link',   # the id's domain, the post's owner's (plan C3): its fetch answers there
                             f'<{object_base(post)}/post/{post.id}>; rel="alternate"; type="application/activity+json"')
        oembed_url = url_for('post.post_oembed', post_id=post.id, _external=True)
        response.headers.add('Link', f'<{oembed_url}>; rel="alternate"; type="application/json+oembed"')
        if current_user.is_anonymous:
            response.headers.set('ETag', quoted_etag(f"{post.id}{sort}_{etag_stamp(post.last_active)}"))
            response.headers.set('Vary', 'Accept, Accept-Language')
            response.headers.set('Cache-Control', 'public, max-age=30')
        else:
            response.headers.set('Vary', 'Accept, Cookie, Accept-Language')
            response.headers.set('Cache-Control', 'private, max-age=15, must-revalidate')

        return response


@bp.route('/post/<int:post_id>/lazy_replies/<nonce>', methods=['GET', 'OPTIONS'])
@login_required_if_private_instance
def post_lazy_replies(post_id, nonce):
    # D1115. This function used to begin `if request.method == 'OPTIONS':
    # return ''`, which could never run: the app-wide `before_request`
    # (app/request_hooks.py) answers every OPTIONS with the CORS response
    # before any view is reached. The arm is removed rather than left as
    # unreachable code that reads like the route's own contract; 'OPTIONS'
    # stays in `methods` so the rule still advertises it.
    post = db.session.get(Post, post_id) or abort(404)

    # D1106. `show_post` defers the thread to this route past a hundred
    # comments, and this route made none of the checks `show_post` makes: a
    # private community's whole conversation was readable by anyone.
    # Measured: `PROBE an2 lazy_replies of a private post: 200 | reply: True`.
    refuse_private_community(post)
    refuse_unpublished_post(post)
    refuse_invisible(post)

    sort = request.args.get('sort', 'hot') if post.archived is None else 'hot'  # archived posts can only show comments sorted by 'hot'
    community = post.community
    user = current_user if current_user.is_authenticated else None

    # user flair
    user_flair = user_flair_on_post(post)

    # Voting history
    if current_user.is_authenticated:
        recently_upvoted_replies = recently_upvoted_post_replies(current_user.id)
        recently_downvoted_replies = recently_downvoted_post_replies(current_user.id)
        reply_collapse_threshold = current_user.reply_collapse_threshold if current_user.reply_collapse_threshold else -1000
    else:
        recently_upvoted_replies = []
        recently_downvoted_replies = []
        reply_collapse_threshold = -10
    
    # Get necessary data for comment rendering
    communities_banned_from_list = communities_banned_from(current_user.get_id()) if current_user.is_authenticated else []
    
    replies = post_replies(post, sort, current_user if current_user.is_authenticated else None)
    more_replies = defaultdict(list)
    if post.cross_posts:
        cbf = communities_banned_from_list
        bc = blocked_communities(current_user.get_id())
        bi = blocked_or_banned_instances(current_user.get_id())
        viewer_id = user.id if user else None
        for cross_posted_post in without_local_only(Post.query.filter(Post.id.in_(post.cross_posts),
                                                                      visible_to_clause(Post, viewer_id)), Post):
            if cross_posted_post.community_id not in cbf \
                    and cross_posted_post.community_id not in bc \
                    and cross_posted_post.community.instance_id not in bi:
                cross_posted_replies = post_replies(cross_posted_post, sort,
                                                    current_user if current_user.is_authenticated else None)
                if len(cross_posted_replies):
                    more_replies[cross_posted_post.community].extend(cross_posted_replies)
    
    return render_template('post/post_reply_lazy.html', 
                           replies=replies, 
                           more_replies=more_replies,
                           post=post, 
                           community=post.community, 
                           nonce=nonce,
                           THREAD_CUTOFF_DEPTH=constants.THREAD_CUTOFF_DEPTH,
                           reply_collapse_threshold=reply_collapse_threshold,
                           recently_upvoted_replies=recently_upvoted_replies,
                           recently_downvoted_replies=recently_downvoted_replies,
                           can_upvote_here=can_upvote(user, community),
                           can_downvote_here=can_downvote(user, community),
                           communities_banned_from_list=communities_banned_from_list,
                           user_notes=user_notes(current_user.get_id()) if current_user.is_authenticated else {},
                           show_deleted=may_see_removed(post, current_user.get_id()),
                           low_bandwidth=request.cookies.get('low_bandwidth', '0') == '1',
                           user_flair=user_flair if current_user.is_authenticated else {},
                           user_pronouns=user_pronouns_on_post(post),
                           upvoted_class='',
                           downvoted_class='')


@bp.route('/post/<int:post_id>/embed', methods=['GET', 'HEAD'])
@block_bots
@login_required_if_private_instance
def post_embed(post_id):
    with limiter.limit('30/minute'):
        post = db.session.get(Post, post_id) or abort(404)
        community: Community = post.community

        if community.banned or post.deleted:
            if current_user.is_anonymous or not may_see_removed(post, current_user.get_id()):
                abort(404)
            else:
                if post.deleted_by == post.user_id:
                    flash(_('This post has been deleted by the author and is only visible to staff and admins.'),
                          'warning')
                else:
                    flash(_('This post has been deleted and is only visible to staff and admins.'), 'warning')

        # D1089. The embed is the post, in a frame: it rendered a PRIVATE
        # community's title and body to an anonymous visitor, and an
        # unpublished post to anyone. `show_post` refuses both. Measured:
        # `PROBE ai1 embed anon: 200 | body: True | title: True` and
        # `PROBE ai3 embed scheduled: 200 | body: True`.
        refuse_private_community(post)
        refuse_unpublished_post(post)
        refuse_invisible(post)

        # If nothing has changed since their last visit, return HTTP 304
        current_etag = f"{post.id}_{etag_stamp(post.last_active)}"
        if current_user.is_anonymous and request_etag_matches(current_etag):
            return return_304(current_etag)

        if post.mea_culpa:
            flash(_('%(name)s has indicated they made a mistake in this post.', name=post.author.user_name), 'warning')

        response = render_template('post/post_embed.html', title=post.title, post=post, show_post_community=True,
                                   etag=f"{post.id}_{etag_stamp(post.last_active)}", embed=True)
        response.headers.set('Vary', 'Accept, Cookie, Accept-Language')
        return response


@bp.route('/post/<int:post_id>/embed_code', methods=['GET', 'HEAD'])
@block_bots
@login_required_if_private_instance
@check_anoobis   # its URL is in the page's hx-get, which crawlers follow as a link
def post_embed_code(post_id):
    post = db.session.get(Post, post_id) or abort(404)
    community = post.community

    # D1089's other half: this page names the post in its title, its
    # breadcrumbs and the snippet it hands out. Measured: `PROBE ai2
    # embed_code anon: 200 | title: True` against a private community.
    refuse_private_community(post)
    refuse_unpublished_post(post)
    refuse_invisible(post)

    # Breadcrumbs
    breadcrumbs = []
    breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
    breadcrumb.text = _('Home')
    breadcrumb.url = '/'
    breadcrumbs.append(breadcrumb)

    if community.topic_id:
        topics = []
        previous_topic = db.session.get(Topic, community.topic_id)
        topics.append(previous_topic)
        while previous_topic.parent_id:
            topic = db.session.get(Topic, previous_topic.parent_id)
            topics.append(topic)
            previous_topic = topic
        topics = list(reversed(topics))

        breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
        breadcrumb.text = _('Topics')
        breadcrumb.url = '/topics'
        breadcrumbs.append(breadcrumb)

        existing_url = '/topic'
        for topic in topics:
            breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
            breadcrumb.text = topic.name
            breadcrumb.url = f"{existing_url}/{topic.machine_name}"
            breadcrumbs.append(breadcrumb)
            existing_url = breadcrumb.url

        breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
        breadcrumb.text = post.title
        breadcrumb.url = f'/post/{post.id}'
        breadcrumbs.append(breadcrumb)
    else:

        breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
        breadcrumb.text = _('Communities')
        breadcrumb.url = '/communities'
        breadcrumbs.append(breadcrumb)

        breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
        breadcrumb.text = post.community.display_name()
        breadcrumb.url = '/c/' + post.community.link()
        breadcrumbs.append(breadcrumb)

        breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
        breadcrumb.text = post.title
        breadcrumb.url = f'/post/{post.id}'
        breadcrumbs.append(breadcrumb)

    return render_template('post/post_embed_code.html', title=_('Embed code for %(post_title)s', post_title=post.title),
                           post=post, breadcrumbs=breadcrumbs)


@bp.route('/post/<int:post_id>/oembed', methods=['GET', 'HEAD'])
@login_required_if_private_instance
def post_oembed(post_id):
    with limiter.limit('10/minute'):
        post = db.session.get(Post, post_id) or abort(404)
        return jsonify(oembed_document(post))


def oembed_document(post):
    """`post`'s oEmbed, refused (aborted) where its page would refuse the reader: the web's oembed link, and
    Mastodon's /api/oembed (app.mastodon.discover)."""
    # D1119. oEmbed is what a chat client or a link preview fetches, so
    # this JSON is the widest possible audience: it carried a PRIVATE
    # community's post title and its author's name to anyone. Measured:
    # `PROBE aq1 oembed of a private post: 200 | title: True`.
    refuse_private_community(post)
    refuse_unpublished_post(post)
    refuse_invisible(post)

    # D1085: the page's placeholder title for a post its author deleted, with the same exception for its viewers
    title = post.title
    if post.deleted and post.deleted_by == post.user_id and not (
            post.community.is_moderator() or post.community.is_owner() or user_access('administer all communities', current_user.get_id(), on=post)):
        title = _('deleted by author')

    iframe_url = url_for('post.post_embed', post_id=post.id, _external=True)
    oembed = {
        "version": "1.0",
        "type": "rich",
        "provider_name": domain_site_name(current_storefront(), g.site),
        "provider_url": storefront_url(),
        "title": title,
        "html": f"<p><iframe src='{iframe_url}' class='piefed-embed' style='max-width: 100%; border: 0' width='400' allowfullscreen='allowfullscreen'></iframe><script src='{storefront_url()}/static/js/embed.js' async='async'></script></p>",
        "width": 400,
        "height": 300,
        "author_name": post.author.display_name(),
    }
    return oembed


# D1021's second site, and the one with the largest reach: as a GET, an
# <img src="/post/5/upvote/default"> cast the viewer's vote on that post, on
# any page an attacker could get them to load. The site's own vote buttons are
# hx-post with no anchor fallback (app/templates/post/_post_voting_buttons.html
# and its masonry twin), and `comment_vote` next door is already POST-only, so
# the GET arm was unused by anything but the forgery.
VOTE_DIRECTIONS = ('upvote', 'downvote', 'reversal')


def known_vote_direction(vote_direction: str) -> None:
    """A path whose direction is none of VOTE_DIRECTIONS names no vote: a 404. Taken as it came, Post.vote raised
    ValueError on it, a 500 to any signed-in person (fuzz-routes finding, 2026-11-13)."""
    if vote_direction not in VOTE_DIRECTIONS:
        abort(404)


@bp.route('/post/<int:post_id>/<vote_direction>/<federate>', methods=['POST'])
@bp.route('/post/<int:post_id>/<vote_direction>/<federate>/<emoji>', methods=['POST'])
@fragment_or_back(to_post)   # modern UI P1: a plain form POST goes back to the page
@login_required
@validation_required
@approval_required
def post_vote(post_id: int, vote_direction, federate, emoji=None):
    known_vote_direction(vote_direction)
    refuse_invisible_ids(post_id=post_id)
    if federate == 'default':
        federate = not current_user.vote_privately
    else:
        federate = federate == 'public'
    return shared_post.vote_for_post(post_id, vote_direction, federate, emoji, SRC_WEB)


def _boost(post_id: int, undo: bool):
    """Boost or take back a boost of a post the viewer may see (modern UI P2 task 3). The shared code refuses a post
    that cannot be boosted (banned, blocked by its author, not open); that is a 403 here."""
    refuse_invisible_ids(post_id=post_id)
    if not undo:   # a scheduled or held post is not there yet: 404, as on its page (security review)
        refuse_unpublished_post(db.session.get(Post, post_id))
    try:
        (shared_post.unboost_post if undo else shared_post.boost_post)(post_id, SRC_WEB)
    except HTTPException:
        raise
    except Exception:
        abort(403)
    return render_template('post/_boost.html', post=db.session.get(Post, post_id))


@bp.route('/post/<int:post_id>/boost', methods=['POST'])
@fragment_or_back(to_post)   # modern UI: a plain form POST goes back to the page
@login_required
@validation_required
@approval_required
def post_boost(post_id: int):
    return _boost(post_id, undo=False)


@bp.route('/post/<int:post_id>/unboost', methods=['POST'])
@fragment_or_back(to_post)
@login_required
@validation_required
@approval_required
def post_unboost(post_id: int):
    return _boost(post_id, undo=True)


@bp.route('/comment/<int:comment_id>/<vote_direction>/<federate>', methods=['POST'])
@fragment_or_back(to_comment)   # modern UI P1: a plain form POST goes back to the page
@login_required
@validation_required
@approval_required
def comment_vote(comment_id, vote_direction, federate):
    known_vote_direction(vote_direction)
    refuse_invisible_ids(reply_id=comment_id)
    if federate == 'default':
        federate = not current_user.vote_privately
    else:
        federate = federate == 'public'
    return vote_for_reply(comment_id, vote_direction, federate, None, SRC_WEB)


@bp.route('/comment/<int:comment_id>/<vote_direction>/<federate>/emoji', methods=['GET', 'POST'])
@login_required
@validation_required
@approval_required
def comment_emoji_reaction(comment_id, vote_direction, federate):
    known_vote_direction(vote_direction)
    refuse_invisible_ids(reply_id=comment_id)
    form = ChooseEmojiForm()
    if request.method == 'POST' and form.validate_on_submit():
        if federate == 'default':
            federate = not current_user.vote_privately
        else:
            federate = federate == 'public'
        retval = vote_for_reply(comment_id, vote_direction, federate, request.form.get('emoji'), SRC_WEB)
        if request.headers.get('HX-Request'):
            return retval
        else:
            comment = db.session.get(PostReply, comment_id)
            fallback = f'/post/{comment.post.id}'
            return redirect(f'{comment.post.slug if comment.post.slug else fallback}#comment_{comment.id}')
    else:
        comment = db.session.get(PostReply, comment_id)
        return render_template('post/choose_emoji.html', post=comment.post, title=_('Choose an emoji'), form=form,
                               emojis=unfiltered_emoji(Emoji.query).order_by(Emoji.token).all())


def _emoji_list():
    """The reaction picker's contents: the member's favourite emoji (spec 2026-12-10-favourite-emoji), the standard
    Unicode set, and a search of every custom emoji the site knows (user.emoji_search)."""
    return render_template('post/emoji_list.html', favourites=favourite_emoji(current_user.id),
                           nonce=g.get('nonce', ''))


# Each URL names its own kind of row, so the hidden-routes gate (app/hidden_routes.py) checks the right table: the
# post one was `/post/<int:comment_id>/...`, which the gate looked up as a reply and answered 404 wherever anything
# is hidden.
@bp.route('/post/<int:post_id>/emoji_list', methods=['GET'])
@login_required
@validation_required
@approval_required
def post_emoji_list(post_id):
    return _emoji_list()


@bp.route('/comment/<int:comment_id>/emoji_list', methods=['GET'])
@login_required
@validation_required
@approval_required
def comment_emoji_list(comment_id):
    return _emoji_list()


# F10: the same three decorators as the vote routes, so an unverified or unapproved
# account cannot cast an emoji upvote either; login_required also checks CSRF
@bp.route('/post/<int:post_id>/emoji_set', methods=['POST'])
@fragment_or_back(to_post)   # modern UI: a plain form POST goes back to the page
@login_required
@validation_required
@approval_required
def post_emoji_set(post_id):
    refuse_invisible_ids(post_id=post_id)
    federate = not current_user.vote_privately

    shared_post.vote_for_post(post_id, 'upvote', federate, request.form.get('emoji'), SRC_WEB)

    post = db.session.get(Post, post_id)

    return render_template('post/_post_reply_teaser_reactions.html', post_reply=post)


@bp.route('/comment/<int:comment_id>/emoji_set', methods=['POST'])
@fragment_or_back(to_comment)   # modern UI: a plain form POST goes back to the page
@login_required
@validation_required
@approval_required
def comment_emoji_set(comment_id):
    refuse_invisible_ids(reply_id=comment_id)
    federate = not current_user.vote_privately

    vote_for_reply(comment_id, 'upvote', federate, request.form.get('emoji'), SRC_WEB)

    post_reply = db.session.get(PostReply, comment_id)

    return render_template('post/_post_reply_teaser_reactions.html', post_reply=post_reply)


@bp.route('/poll/<int:post_id>/vote', methods=['POST'])
@login_required
@validation_required
@approval_required
def poll_vote(post_id):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    poll_data = db.session.get(Poll, post_id) or abort(404)
    # D1122. A form field is whatever the caller sends, and this one was read
    # with a bare `int()`: `TypeError: int() argument must be a string, a
    # bytes-like object or a real number, not 'NoneType'`
    # (app/post/routes.py:734), measured, for a submission with no choice
    # ticked -- which is what a poll form sends when nobody ticks anything.
    if poll_data.mode == 'single':
        try:
            votes = int(request.form.get('poll_choice'))
        except (TypeError, ValueError):
            flash(_('Choose an option first.'), 'error')
            return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post_id))
    else:
        votes = request.form.getlist('poll_choice[]')
    if shared_post.vote_for_poll(post_id, votes, SRC_WEB) is not False:
        flash(_('Vote has been cast.'))

    return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post_id))


@bp.route('/post/<int:post_id>/comment/<int:comment_id>')
@login_required_if_private_instance
@check_anoobis
def continue_discussion(post_id, comment_id):
    block_honey_pot()

    post = db.session.get(Post, post_id) or abort(404)
    comment = db.session.get(PostReply, comment_id) or abort(404)

    # D1077's family. Every access test below is made against the POST from
    # the URL, and the comment was fetched independently -- so pairing one
    # community's post id with another's comment id made this page answer for
    # a reply that is not part of this conversation. Measured: `PROBE ad1
    # status: 200 | private body visible: True`.
    if comment.post_id != post.id:
        abort(404)

    refuse_private_community(post)
    refuse_invisible(post)
    refuse_local_only_comment(comment)

    if post.community.banned or post.deleted or comment.deleted:
        if not may_see_removed(post, current_user.get_id()):
            abort(404)
        else:
            if comment.deleted:
                flash(_('This comment has been deleted and is only visible to staff and admins.'), 'warning')
            else:
                if post.deleted_by == post.user_id:
                    flash(_('This post has been deleted by the author and is only visible to staff and admins.'), 'warning')
                else:
                    flash(_('This post has been deleted and is only visible to staff and admins.'), 'warning')

    # the post page's own gates (NSFW/NSFL login, restricted country, private community), as show_post applies them
    refusal = post_refusal(post)
    if refusal == NEEDS_LOGIN:
        flash(_('This post is only visible to logged in users.'))
        return redirect(url_for("auth.login", next=f"/post/{post_id}"))
    if refusal is not None:
        abort(refusal)

    mods = post.community.moderators()
    is_moderator = current_user.is_authenticated and any(mod.user_id == current_user.id for mod in mods)
    if post.community.private_mods:
        mod_list = []
    else:
        mod_user_ids = [mod.user_id for mod in mods]
        mod_list = without_local_only_actors(User.query.filter(User.id.in_(mod_user_ids), User.deleted.is_(False)),
                                             User).all()
    replies = get_comment_branch(post, comment.id, 'top', current_user if current_user.is_authenticated else None)

    # Voting history
    if current_user.is_authenticated:
        recently_upvoted = recently_upvoted_posts(current_user.id)
        recently_downvoted = recently_downvoted_posts(current_user.id)
        recently_upvoted_replies = recently_upvoted_post_replies(current_user.id)
        recently_downvoted_replies = recently_downvoted_post_replies(current_user.id)

        show_reason_why_no_federation(post.community.instance_id)
    else:
        recently_upvoted = []
        recently_downvoted = []
        recently_upvoted_replies = []
        recently_downvoted_replies = []

    # Polls
    poll_results = False
    poll_choices = []
    poll_data = None
    poll_total_votes = 0
    has_voted = False
    if post.type == POST_TYPE_POLL:
        poll_data = db.session.get(Poll, post.id)
        if poll_data:
            poll_choices = PollChoice.query.filter_by(post_id=post.id).order_by(PollChoice.sort_order).all()
            poll_total_votes = poll_data.total_votes()
            if current_user.is_authenticated:
                has_voted = poll_data.has_voted(current_user.id)

    # Events
    event = None
    if post.type == POST_TYPE_EVENT:
        event = Event.query.filter_by(post_id=post.id).first()
    
    parent_id = None
    if comment.parent_id:
        parent_comment = db.session.get(PostReply, comment.parent_id)
        if parent_comment and not parent_comment.deleted:
            parent_id = comment.parent_id

    # user flair
    user_flair = user_flair_on_post(post)

    # a hidden comment renders as a placeholder, so its body must not reach the page head either
    description = shorten_string(markdown_to_text(comment.body), 200) if comment.body and can_view(comment, current_user.get_id()) else None
    og_image = post.image.source_url if post.image_id else None

    response = render_template('post/continue_discussion.html', title=post.title,
                               post=post, mods=mod_list, has_voted=has_voted, poll_results=poll_results,
                               poll_data=poll_data,
                               poll_choices=poll_choices, poll_total_votes=poll_total_votes,
                               event=event, description=description, og_image=og_image,
                               is_moderator=is_moderator, comment=comment, replies=replies,
                               markdown_editor=current_user.is_authenticated and current_user.markdown_editor,
                               recently_upvoted=recently_upvoted, recently_downvoted=recently_downvoted,
                               recently_upvoted_replies=recently_upvoted_replies,
                               recently_downvoted_replies=recently_downvoted_replies,
                               community=post.community, parent_id=parent_id,
                               community_flair=shared_flair.get_comm_flair_list(post.community),
                               user_notes=user_notes(current_user.get_id()) if current_user.is_authenticated else {},
                               user_pronouns = user_pronouns_on_post(post), user_flair=user_flair,
                               SUBSCRIPTION_OWNER=SUBSCRIPTION_OWNER, SUBSCRIPTION_MODERATOR=SUBSCRIPTION_MODERATOR,
                               inoculation=inoculation[randint(0, len(inoculation) - 1)] if g.site.show_inoculation_block else None)

    if current_user.is_anonymous:
        response.headers.set('Cache-Control', 'public, max-age=30')
    else:
        response.headers.set('Cache-Control', 'private, max-age=15, must-revalidate')

    return response


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/ajax/<nonce>', methods=['POST'])
@login_required_if_private_instance
def continue_discussion_ajax(post_id, comment_id, nonce):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    comment = db.session.get(PostReply, comment_id) or abort(404)

    # D1077's family: the same page, fetched by the front end.
    if comment.post_id != post.id:
        abort(404)
    refuse_local_only_comment(comment)

    refuse_private_community(post)

    mods = post.community.moderators()
    if post.community.private_mods:
        mod_list = []
    else:
        mod_user_ids = [mod.user_id for mod in mods]
        mod_list = without_local_only_actors(User.query.filter(User.id.in_(mod_user_ids), User.deleted.is_(False)),
                                             User).all()
    replies = get_comment_branch(post, comment.id, 'top', current_user if current_user.is_authenticated else None)

    # user flair
    user_flair = user_flair_on_post(post)

    # Voting history
    if current_user.is_authenticated:
        recently_upvoted_replies = recently_upvoted_post_replies(current_user.id)
        recently_downvoted_replies = recently_downvoted_post_replies(current_user.id)
        reply_collapse_threshold = current_user.reply_collapse_threshold if current_user.reply_collapse_threshold else -1000

    else:
        recently_upvoted_replies = []
        recently_downvoted_replies = []
        reply_collapse_threshold = -10

    communities_banned_from_list = communities_banned_from(current_user.get_id()) if current_user.is_authenticated else []

    response = render_template('post/continue_discussion_ajax.html',
                               post=post, mods=mod_list,
                               replies=replies,
                               community=post.community,
                               nonce=nonce,
                               THREAD_CUTOFF_DEPTH=1000,
                               reply_collapse_threshold=reply_collapse_threshold,
                               recently_upvoted_replies=recently_upvoted_replies,
                               recently_downvoted_replies=recently_downvoted_replies,
                               can_upvote_here=can_upvote(current_user, post.community) if current_user.is_authenticated else True,
                               can_downvote_here=can_downvote(current_user, post.community) if current_user.is_authenticated else True,
                               communities_banned_from_list=communities_banned_from_list,
                               user_notes=user_notes(current_user.get_id()) if current_user.is_authenticated else {},
                               show_deleted=may_see_removed(post, current_user.get_id()),
                               low_bandwidth=request.cookies.get('low_bandwidth', '0') == '1',
                               user_flair=user_flair if current_user.is_authenticated else {},
                               user_pronouns=user_pronouns_on_post(post),
                               upvoted_class='',
                               downvoted_class='')
    response.headers.set('Vary', 'Accept, Cookie, Accept-Language')
    return response


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/reply', methods=['GET', 'POST'])
@login_required
def add_reply(post_id: int, comment_id: int):
    # this route is used when JS is disabled
    if current_user.banned or current_user.ban_comments or user_ip_banned():
        return show_ban_message()
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)

    if not post.comments_enabled:
        flash(_('Comments have been disabled.'), 'warning')
        return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post_id))

    in_reply_to = db.session.get(PostReply, comment_id) or abort(404)
    refuse_invisible(in_reply_to)

    # D1077's family, on the write side: without this a reply could be
    # attached to a parent in a different post -- and a different community --
    # from the one whose permissions were just checked.
    if in_reply_to.post_id != post.id:
        abort(404)

    mods = post.community.moderators()
    is_moderator = current_user.is_authenticated and any(mod.user_id == current_user.id for mod in mods)
    if post.community.private_mods:
        mod_list = []
    else:
        mod_user_ids = [mod.user_id for mod in mods]
        mod_list = without_local_only_actors(User.query.filter(User.id.in_(mod_user_ids), User.deleted.is_(False)),
                                             User).all()

    if in_reply_to.author.has_blocked_user(current_user.id):
        flash(_('You cannot reply to %(name)s', name=in_reply_to.author.display_name()))
        return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post_id))

    form = NewReplyForm()
    form.language_id.choices = select_choices(languages_for_form())
    if form.validate_on_submit():
        stamp_activity(current_user)
        apply_audit(current_user, 'ip_address', audit_ip(current_user, ip_address()))

        try:
            reply = make_reply(form, post, in_reply_to.id, SRC_WEB)
        except Exception as ex:
            flash(_('Your reply was not accepted because %(reason)s', reason=str(ex)), 'error')
            if in_reply_to.depth <= constants.THREAD_CUTOFF_DEPTH:
                return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post_id, _anchor=f'comment_{in_reply_to.id}'))
            else:
                return redirect(url_for('post.continue_discussion', post_id=post_id, comment_id=in_reply_to.parent_id))

        if reply.depth <= constants.THREAD_CUTOFF_DEPTH:
            return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post_id, _anchor=f'comment_{reply.id}'))
        else:
            return redirect(url_for('post.continue_discussion', post_id=post_id, comment_id=reply.parent_id))
    else:
        form.notify_author.data = True
        form.language_id.data = current_user.language_id or g.site.language_id

        return render_template('post/add_reply.html', title=post.title, post=post,
                               is_moderator=is_moderator, form=form, comment=in_reply_to,
                               markdown_editor=current_user.is_authenticated and current_user.markdown_editor,
                               mods=mod_list,
                               community=post.community,
                               SUBSCRIPTION_OWNER=SUBSCRIPTION_OWNER, SUBSCRIPTION_MODERATOR=SUBSCRIPTION_MODERATOR,
                               inoculation=inoculation[randint(0, len(inoculation) - 1)] if g.site.show_inoculation_block else None,
                               )


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/reply_inline/<nonce>', methods=['GET', 'POST'])
@login_required
def add_reply_inline(post_id: int, comment_id: int, nonce):
    # this route is called by htmx and returns a html fragment representing a form that can be submitted to make a new reply
    # it also accepts the POST from that form and makes the reply. All the JS in the response needs a nonce from the parent page
    # to keep CSP happy and that nonce needs to be used by any replies to this reply so it's nonces all the way down.
    if current_user.banned or current_user.ban_comments or user_ip_banned():
        return _('You have been banned.')
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    if not can_create_post_reply(current_user, post.community):
        return _('You are not permitted to comment in this community')

    if not post.comments_enabled:
        return _('Comments have been disabled.')

    in_reply_to = db.session.get(PostReply, comment_id) or abort(404)
    refuse_invisible(in_reply_to)

    # D1092. D1077's family, ninth site and the worst of them: every
    # permission above is tested against `post.community`, and the reply is
    # then attached to `in_reply_to`. Pairing a public post's id with a
    # comment id from a PRIVATE community grafted a new reply onto that
    # community's conversation. Measured: `PROBE ak1 status=200 | replies
    # made=1 | child post_id=1 parent post_id=2`.
    if in_reply_to.post_id != post.id:
        abort(404)

    if in_reply_to.author.has_blocked_user(current_user.id):
        return _('You cannot reply to %(name)s', name=in_reply_to.author.display_name())
    if not in_reply_to.replies_enabled:
        return _('This comment cannot be replied to.')

    if request.method == 'GET':
        # Get the language of the user being replied to
        recipient_language_id = in_reply_to.language_id or in_reply_to.author.language_id
        recipient_language_code = None
        recipient_language_name = None
        if recipient_language_id and (current_user.language_id and current_user.language_id != recipient_language_id):
            lang = db.session.get(Language, recipient_language_id)
            if lang:
                recipient_language_code = lang.code
                recipient_language_name = lang.name

        author_banned = False
        if in_reply_to.author.banned or in_reply_to.community_id in communities_banned_from(in_reply_to.author.id):
            author_banned = True

        # Get selected text and pre-populate the textarea with it quoted
        to_quote = request.args.get("selectedText")

        if to_quote:
            selected_lines = to_quote.splitlines()
            quoted_lines = []
            
            for line in selected_lines:
                quoted_lines.append("> " + line)

            quoted_text = "\n".join(quoted_lines) + "\n\n"
        else:
            quoted_text = ""

        return render_template('post/add_reply_inline.html', post_id=post_id, comment_id=comment_id, nonce=nonce,
                               languages=languages_for_form(), markdown_editor=current_user.markdown_editor,
                               recipient_language_id=recipient_language_id,
                               recipient_language_code=recipient_language_code,
                               recipient_language_name=recipient_language_name,
                               in_reply_to=in_reply_to, author_banned=author_banned,
                               user_pronouns=user_pronouns_on_post(post),
                               low_bandwidth=request.cookies.get('low_bandwidth', '0') == '1',
                               quoted_text=quoted_text)
    else:
        content = request.form.get('body', '').strip()
        # D1093. A form field is whatever the caller sends: absent, empty, or
        # not a number. `int(None)` is `TypeError: int() argument must be a
        # string, a bytes-like object or a real number, not 'NoneType'`
        # (app/post/routes.py:1005), measured -- a 500 for a request the
        # instance's own language setting can answer.
        try:
            language_id = int(request.form.get('language_id'))
        except (TypeError, ValueError):
            language_id = None
        # A number that names no language was an IntegrityError on the reply's foreign key, then a TypeError in the
        # handler that caught it: a 500 (found by the modern UI P1 tests). Out of int4's range it never reached the
        # lookup either. Either way it is answered as no language at all.
        if language_id is None or not 0 < language_id < 2 ** 31 or db.session.get(Language, language_id) is None:
            language_id = current_user.language_id or g.site.language_id

        if content == '':
            return f'<div id="reply_to_{comment_id}" class="hidable"></div>'  # do nothing, just hide the form
        try:
            base = owner_base(current_user)   # the author's federating base names the comment (plan C3)
            reply = new_reply(current_user, post, in_reply_to=in_reply_to,
                                  body=piefed_markdown_to_lemmy_markdown(content, base),
                                  body_html=markdown_to_html(content, link_base=base), notify_author=True,
                                  language_id=language_id, distinguished=False, answer=False)
        except PostReplyValidationError as e:
            # D1094. This was not an f-string, so the id was the literal
            # `reply_to_{comment_id}` and htmx had no element to swap: the
            # refusal was rendered into nothing and the form simply sat there.
            return f'<div id="reply_to_{comment_id}" class="hidable"><span class="red">' + str(e) + '</span></div>'

        current_user.language_id = language_id
        reply.ap_id = reply.profile_id()
        db.session.commit()

        # Federate the reply
        task_selector('make_reply', reply_id=reply.id, parent_id=in_reply_to.id)

        user_flair = {}
        if current_user.is_authenticated:
            for u_flair in UserFlair.query.filter(UserFlair.community_id == post.community_id,
                                                  UserFlair.user_id == current_user.id):
                user_flair[u_flair.user_id] = u_flair.flair

        return render_template('post/add_reply_inline_result.html', post_reply=reply, user_flair=user_flair,
                               nonce=nonce)


@bp.route('/comment/<int:comment_id>/cancel_inline', methods=['POST'])
def cancel_inline(comment_id:int):
    return f'<div id="reply_to_{comment_id}" class="hidable"></div>' # Hide the form


@bp.route('/post/<int:post_id>/options_menu', defaults={'offer_markdown_source': 'False'}, methods=['GET'])
@bp.route('/post/<int:post_id>/<string:offer_markdown_source>/options_menu', methods=['GET'])
@block_bots
@login_required_if_private_instance
@check_anoobis   # its URL is in the page's hx-get, which crawlers follow as a link
def post_options(post_id: int, offer_markdown_source: str):
    post = db.session.get(Post, post_id) or abort(404)

    # D1123. `post_reply_options` next door got this check in slice A and its
    # post-level twin did not: the menu names the post and offers its actions.
    refuse_private_community(post)
    refuse_invisible(post)

    if post.deleted:
        if current_user.is_anonymous:
            abort(404)

    existing_bookmark = []
    hidden = False
    if current_user.is_authenticated:
        existing_bookmark = PostBookmark.query.filter(PostBookmark.post_id == post_id,
                                                      PostBookmark.user_id == current_user.id).first()
        hidden = current_user.has_hidden_post(post)

    return render_template('post/post_options.html', post=post, existing_bookmark=existing_bookmark, hidden=hidden, offer_markdown_source=offer_markdown_source,
                           may_site_hide=current_user.is_authenticated and site_hidden.may_hide(current_user, post))


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/options_menu', methods=['GET'])
@block_bots
@login_required_if_private_instance
@check_anoobis   # its URL is in the page's hx-get, which crawlers follow as a link
def post_reply_options(post_id: int, comment_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    post_reply = db.session.get(PostReply, comment_id) or abort(404)

    # D1077's family: this page is reached with both ids and shows the reply.
    if post_reply.post_id != post.id:
        abort(404)

    refuse_private_community(post)
    refuse_invisible(post)
    refuse_invisible(post_reply)

    if post.deleted or post_reply.deleted:
        if current_user.is_anonymous:
            abort(404)

    existing_bookmark = []
    if current_user.is_authenticated:
        existing_bookmark = PostReplyBookmark.query.filter(PostReplyBookmark.post_reply_id == comment_id,
                                                           PostReplyBookmark.user_id == current_user.id).first()

    return render_template('post/post_reply_options.html', post=post, post_reply=post_reply,
                           existing_bookmark=existing_bookmark)


@bp.route('/post/<int:post_id>/source/<state>', methods=['GET'])
@login_required
def post_source(post_id: int, state: str):
    # This should just be accessed by htmx
    if not request.headers.get('HX-Request'):
        abort(400)
    
    post = db.session.get(Post, post_id)

    # D1112. The markdown source of a post is the post. This route made no
    # private-community check, and a post with no body at all -- every link
    # post -- was `TypeError: argument of type 'NoneType' is not iterable` on
    # the `'````' in post.body` below. Both answer with the same fragment the
    # route already uses for a post it will not show, which withholds the
    # post's existence as well as its text.
    if post is not None and (post.body is None or
                             not can_view_private(post.community) or
                             not can_view(post, current_user.get_id())):
        post = None

    if not post or state not in ['show', 'hide'] or (post.deleted and not user_access('administer all communities', current_user.get_id(), on=post)):
        post_body = markdown_to_html(_("Something went wrong and a post could not be found."))
        
        return render_template("post/_post_source_swap.html", post_body=post_body, state="hide", post_id=post_id)
    
    if state == "show":
        post_body = '<pre><code>' + str(escape(post.body)) + '</code></pre>'
        
        return render_template("post/_post_source_swap.html", post_body=post_body, state="show", post_id=post_id)
    
    elif state == "hide":
        post_body = post.body_html

        return render_template("post/_post_source_swap.html", post_body=post_body, state="hide", post_id=post_id)


def _in_event_timezone(moment: datetime | None, event_tz: ZoneInfo) -> datetime | None:
    """A naive-UTC event time as the naive wall-clock time in `event_tz`; None stays None."""
    if moment is None:
        return None
    return moment.replace(tzinfo=ZoneInfo('UTC')).astimezone(event_tz).replace(tzinfo=None)


def _location_text(location, key: str) -> str | None:
    """One text field of an event's stored location. A peer's location may be any
    JSON (None, a list, an object missing the key or holding a non-text value), and
    anything but text is left out of the form rather than crashing it."""
    value = location.get(key) if isinstance(location, dict) else None
    return value if isinstance(value, str) else None


@bp.route('/post/<int:post_id>/edit', methods=['GET', 'POST'])
@login_required
def post_edit(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    post_type = post.type
    if post.type == POST_TYPE_ARTICLE:
        form = CreateDiscussionForm()
    elif post.type == POST_TYPE_LINK:
        form = CreateLinkForm()
    elif post.type == POST_TYPE_IMAGE:
        if post.image and post.image.source_url and is_local_image_url(post.image.source_url):
            form = EditImageForm()
        else:
            form = CreateLinkForm()
            post_type = POST_TYPE_LINK
    elif post.type == POST_TYPE_VIDEO:
        if is_video_url(post.url):
            form = CreateVideoForm()
        else:
            form = CreateLinkForm()
            post_type = POST_TYPE_LINK
    elif post.type == POST_TYPE_POLL:
        form = CreatePollForm()
        del form.finish_in
    elif post.type == POST_TYPE_EVENT:
        form = CreateEventForm()
    elif post.type == POST_TYPE_GALLERY:
        form = CreateGalleryForm()
    else:
        abort(404)

    del form.communities
    del form.visibility     # Amendment B: visibility is fixed at creation
    del form.private_microblog     # and so is whether it federates (spec 2026-11-22-private-microblogs)
    if 'episode_number' in form and not episode_form_wanted(post.community, post):
        del form.episode_number, form.season, form.explicit

    media_url_field = None
    if media_of(post) is not None:   # A13.7: the media's URL is shown, not edited
        media_url_field = form.video_url if post_type == POST_TYPE_VIDEO else form.link_url
        media_url_field.render_kw = {**(media_url_field.render_kw or {}), 'readonly': True}

    flair_choices = flair_for_form(post.community_id)
    if len(flair_choices):
        form.flair.choices = select_choices(flair_choices)
    else:
        del form.flair

    mods = post.community.moderators()
    if post.community.private_mods:
        mod_list = []
    else:
        mod_user_ids = [mod.user_id for mod in mods]
        mod_list = without_local_only_actors(User.query.filter(User.id.in_(mod_user_ids), User.deleted.is_(False)),
                                             User).all()

    if post.user_id == current_user.id:

        if post.community.id in communities_banned_from(current_user.id) or user_ip_banned():
            abort(403)

        if g.site.enable_nsfl is False:
            form.nsfl.render_kw = {'disabled': True}
        if post.community.nsfw:
            form.nsfw.data = True
            form.nsfw.render_kw = {'disabled': True}
        if post.community.nsfl:
            form.nsfl.data = True
            # D1095. This disabled the NSFW box, not the NSFL one: an NSFL
            # community left its own box editable and locked the wrong one.
            form.nsfl.render_kw = {'disabled': True}

        form.language_id.choices = select_choices(languages_for_form())

        if form.validate_on_submit() and not refused_media_change(post, media_url_field):
            try:
                # A13.6/A13.7: video is uploaded only with a new post, never by an edit
                uploaded_file = request.files.get('image_file') if post_type == POST_TYPE_IMAGE or post_type == POST_TYPE_EVENT else None
                # a gallery's pictures, slot by slot (spec 2026-11-01 G-6)
                album = gallery_form_pictures(form, post) if post_type == POST_TYPE_GALLERY else None
                shared_post.edit_post(form, post, post_type, SRC_WEB, uploaded_file=uploaded_file, album=album)
                flash(Markup(_('Your changes have been saved. <a href="/post/%(post_id)d/edit">Edit it</a> if you notice any typos!')))
            except Exception as ex:
                flash(_('Your edit was not accepted because %(reason)s', reason=str(ex)), 'error')
                if current_app.debug:
                    raise ex
                abort(401)

            return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id))
        else:
            event_online = None
            form.title.data = post.title
            form.body.data = post.body
            form.notify_author.data = post.notify_author
            # D1096. These run BELOW the community's own test above, so the
            # forced value was overwritten by the post's and the disabled box
            # rendered UNCHECKED -- the page said "not NSFW" for a post in a
            # community where NSFW is not optional. `or` keeps whichever is
            # set.
            form.nsfw.data = post.nsfw or post.community.nsfw
            form.nsfl.data = post.nsfl or post.community.nsfl
            form.ai_generated.data = post.ai_generated
            form.sticky.data = post.sticky
            form.language_id.data = post.language_id
            form.tags.data = form_tags_string(post)
            form.repeat.data = post.repeat
            form.scheduled_for.data = post.scheduled_for
            form.timezone.data = post.timezone if post.timezone else current_user.timezone
            if 'episode_number' in form:
                episode = episode_of(post)
                form.episode_number.data = episode.get('episode_number')
                form.season.data = episode.get('season')
                form.explicit.data = episode.get('explicit', False)
            if form.flair:
                form.flair.data = [flair.id for flair in post.flair]
            if post_type == POST_TYPE_LINK:
                form.link_url.data = post.url
                form.image_alt_text.data = post.image.alt_text if post.image_id else ''
            elif post_type == POST_TYPE_IMAGE:
                # existing_image = True
                form.image_alt_text.data = post.image.alt_text
                path = post.image.file_path
                # This is fallback for existing entries
                if not path:
                    path = "app/" + post.image.source_url.replace(
                        f"{current_app.config['SERVER_URL']}/", ""
                    )
                if not path.startswith('http'):
                    try:
                        with open(path, "rb") as file:
                            form.image_file.data = file.read()
                    except FileNotFoundError:
                        pass

            elif post_type == POST_TYPE_VIDEO:
                form.video_url.data = post.url
            elif post_type == POST_TYPE_GALLERY:
                # Pre-populate gallery form with existing images, sorted by weight
                # Query gallery files with their weights from the post_file table
                existing_images = db.session.query(File).join(
                    post_file, (post_file.c.file_id == File.id) & (post_file.c.post_id == post.id)
                ).order_by(post_file.c.weight).all()
                for i, entry in enumerate(form.images):
                    if i < len(existing_images):
                        # Set the alt text for existing images
                        entry.alt_text.data = existing_images[i].alt_text
            elif post_type == POST_TYPE_POLL:
                poll = Poll.query.filter_by(post_id=post.id).first()
                form.mode.data = poll.mode
                form.local_only.data = poll.local_only
                i = 1
                for choice in PollChoice.query.filter_by(post_id=post.id).order_by(PollChoice.sort_order).all():
                    form_field = getattr(form, f"choice_{i}")
                    form_field.data = choice.choice_text
                    i += 1
            elif post_type == POST_TYPE_EVENT:
                event = Event.query.filter_by(post_id=post.id).first()
                # event.start / event.end are stored as naive UTC - show them in the event's timezone
                event_tz = ZoneInfo(event.timezone) if event.timezone else ZoneInfo('UTC')
                # a federated event may lack either time; the field is then left empty
                form.start_datetime.data = _in_event_timezone(event.start, event_tz)
                form.end_datetime.data = _in_event_timezone(event.end, event_tz)
                form.event_timezone.data = event.timezone
                form.max_attendees.data = event.max_attendees
                form.more_info_url.data = event.more_info_url  # R223
                form.online.data = event.online
                if event.online:
                    form.online_link.data = event.online_link
                else:
                    form.irl_address.data = _location_text(event.location, 'address')
                    form.irl_city.data = _location_text(event.location, 'city')
                    form.irl_country.data = _location_text(event.location, 'country')
                event_online = event.online

            if not (post.community.is_moderator() or post.community.is_owner() or user_access('administer all communities', current_user.get_id(), on=post)):
                form.sticky.render_kw = {'disabled': True}
            return render_template('post/post_edit.html', title=_('Edit post'), form=form,
                                   post_type=post_type, community=post.community, post=post,
                                   gallery_slots=max_album_images() if post_type == POST_TYPE_GALLERY else 0,
                                   visibility_text=visibility_name(post) if is_local_microblogs(post.community) else None,
                                   markdown_editor=current_user.markdown_editor, mods=mod_list,
                                   event_online=event_online,
                                   inoculation=inoculation[randint(0, len(inoculation) - 1)] if g.site.show_inoculation_block else None,
                                   )
    else:
        abort(401)


@bp.route('/post/<int:post_id>/delete', methods=['GET', 'POST'])
@login_required
def post_delete(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible_unless_moderating(post)
    community = post.community
    if post.user_id == current_user.id or shared_post.can_mod_post(post, current_user, 'remove and restore content'):
        if post.community.id in communities_banned_from(current_user.id) or user_ip_banned():
            abort(403)
        form = DeleteConfirmationForm()
        if form.validate_on_submit():
            if post.user_id != current_user.id:
                shared_post.mod_remove_post(post.id, form.reason.data, SRC_WEB, None)
            else:
                shared_post.delete_post(post.id, True, SRC_WEB, None)
            flash(_('Post deleted.'))
            # The posted `referrer` field is user-supplied, so it gets the
            # same origin check as every other redirect target. The `if ref`
            # also fixes a TypeError when the field is absent entirely --
            # `'/post/' not in None` raises.
            ref = safe_redirect_target(request.form.get('referrer'), '')
            if ref and '/post/' not in ref:
                return redirect(ref)
            else:
                return redirect(url_for('activitypub.community_profile',
                                        actor=community.link()))
        else:
            form.referrer.data = referrer(url_for('activitypub.community_profile',
                                                  actor=community.link()))
            if can_view(post, current_user.id):
                title = _('Are you sure you want to delete the post "%(post_title)s"?', post_title=post.title)
            else:  # a moderator acting on a post they may not see (D19) is not told what it says
                title = _('Are you sure you want to delete this post?')
            return render_template('generic_form.html', title=title, form=form)
    else:
        # D1098. There was no `else`, so a caller who is not permitted fell
        # off the end and the view returned None: `TypeError: The view
        # function for 'post.post_delete' did not return a valid response`
        # -- measured, a 500 in the logs in place of the refusal that was
        # meant. D1012's shape (fact 500).
        abort(401)


@bp.route('/post/<int:post_id>/restore', methods=['POST'])
@login_required
def post_restore(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible_unless_moderating(post)
    if post.user_id == current_user.id or shared_post.can_mod_post(post, current_user, 'remove and restore content'):
        if post.deleted_by == post.user_id:
            shared_post.restore_post(post.id, SRC_WEB, None)
        elif shared_post.can_mod_post(post, current_user, 'remove and restore content'):
            shared_post.mod_restore_post(post.id, '', SRC_WEB, None)
        else:
            abort(403)  # D421: an author may not undo a moderator's removal

        flash(_('Post has been restored.'))
    return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id))


@bp.route('/post/<int:post_id>/purge', methods=['POST'])
@login_required
def post_purge(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible_unless_moderating(post)
    if not post.deleted:
        abort(404)
    if shared_post.may_purge_post(post, current_user):   # Lemmy's admin/purge/post asks the same
        shared_post.purge_post(post)
        flash(_('Post purged.'))
    else:
        abort(401)

    if not can_view(post, current_user.id):  # a moderator who may not see the post is not shown who wrote it (D19)
        return redirect(url_for('activitypub.community_profile',
                                actor=post.community.link()))
    return redirect(url_for('user.show_profile_by_id', user_id=post.user_id))


def _translate_source(item, v) -> str:
    """The translator's source language for what `v` shows of `item`. A variant's language may not be loaded in
    LibreTranslate (LT_LOAD_ONLY), which fails the call, so a variant is translated from auto-detection ('auto'). For the default, a source
    equal to the site language might just mean the author did not specify one, so that is 'auto' too."""
    default = item.language.code if item.language_id else 'und'
    if v.code != default or v.code == 'und' or v.code == site_language_code():
        return 'auto'
    return v.code


def translated(item, target: str) -> dict:
    """`item`, a post or a comment, as the configured translator (TRANSLATE_ENDPOINT) puts the variant shown of it into
    `target`: its body, then a post's title (None for a comment's), each '' when the translator failed, and the source
    language asked for. The web's translate buttons and a Mastodon app's translate (app.mastodon.status_extras)."""
    v = variants.shown(item)
    source = _translate_source(item, v)
    body = libretranslate_string(v.body_html, source=source, target=target)
    title = libretranslate_string(v.title, source=source, target=target) if isinstance(item, Post) else None
    return {'body_html': body, 'title': title, 'source': source}


@bp.route('/post_teaser/<int:post_id>/translate', methods=['POST'])
@login_required
def post_teaser_translate(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    refuse_private_community(post)  # D1124
    if current_app.config['TRANSLATE_ENDPOINT']:
        recipient_language = get_recipient_language(current_user.id)
        v = variants.shown(post)
        source = _translate_source(post, v)
        # The teaser shows the content warning or the body's first paragraph under the title (a microblog's
        # title is hidden, so that is all it shows); it is translated too and swapped into the teaser's
        # `post_preview_<id>` element out of band. Translated before the title, so the title is the last call.
        preview = ''
        if post.body_html:
            if v.cw:
                preview = f'<p>{escape(libretranslate_string(v.cw, source=source, target=recipient_language))}</p>'
            elif first_paragraph(v.body_html):
                preview = allowlist_html(libretranslate_string(first_paragraph(v.body_html),
                                                               source=source, target=recipient_language))
        result_title = libretranslate_string(v.title,
                                             source=source,
                                             target=recipient_language)
        post_url = post.slug if post.slug else f"/post/{post.id}"
        # D1381. Both values are interpolated into HTML this route returns and
        # htmx swaps into the page, and neither is ours: `result_title` is
        # whatever the configured TRANSLATE_ENDPOINT answered, and `post.slug`
        # is built from `community.name`, which for a remote community comes
        # from the peer's actor document and restricts no characters (fact 797).
        # A title is text, so it is escaped; the slug sits inside an attribute,
        # so it is escaped too.
        # Rendered through a template (autoescaped), so a modern page gets its own markup (app/ui.py).
        return render_template('post/_translated_teaser.html', post=post, post_url=post_url, title=result_title,
                               preview=Markup(preview), language=recipient_language)
    return _('Translation is not configured on this instance.')  # D1126


@bp.route('/post/<int:post_id>/translate', methods=['POST'])
@login_required
def post_translate(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)

    # D1124. Translation hands back the text it was given, so these three
    # routes are read surfaces for the body and the title -- and none of them
    # asked whose community it is. They also send that text to the configured
    # LibreTranslate endpoint, so a private community's post left the instance
    # as well as reaching the caller.
    refuse_private_community(post)

    if current_app.config['TRANSLATE_ENDPOINT']:
        recipient_language = get_recipient_language(current_user.id)
        done = translated(post, recipient_language)
        result, result_title = done['body_html'], done['title']
        # D1381, as above. The body is meant to be HTML -- it is the translation
        # of `body_html` -- so it goes through the sanitiser every other
        # `body_html` reader relies on rather than being escaped; the title is
        # text and is escaped. A translation endpoint is a network service whose
        # answer had been trusted verbatim.
        return render_template('post/_translated_post.html', post=post, body=Markup(allowlist_html(result)),
                               title=result_title, language=recipient_language)
    # D1126. D1113's shape on three more routes: the whole body is inside
    # `if current_app.config['TRANSLATE_ENDPOINT']:` with no else, so an
    # instance that has not configured a translator answered `TypeError: The
    # view function ... did not return a valid response` rather than saying so.
    return _('Translation is not configured on this instance.')


@bp.route('/post_reply/<int:post_reply_id>/translate', methods=['POST'])
@login_required
def post_reply_translate(post_reply_id: int):
    post_reply = db.session.get(PostReply, post_reply_id) or abort(404)
    refuse_invisible(post_reply)
    refuse_private_community(post_reply.post)  # D1124
    if current_app.config['TRANSLATE_ENDPOINT']:
        recipient_language = get_recipient_language(current_user.id)
        result = translated(post_reply, recipient_language)['body_html']
        return render_template('post/_translated_reply.html', post_reply=post_reply, language=recipient_language,
                               body=Markup(allowlist_html(result)))
    return _('Translation is not configured on this instance.')  # D1126


@bp.route('/post/<int:post_id>/reminder', methods=['GET', 'POST'])
@login_required
def post_reminder(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    if post.community.id in communities_banned_from(current_user.id):
        abort(403)
    form = NewReminderForm()
    if form.validate_on_submit():
        remind_at = dateparser.parse(form.remind_at.data, settings={'RELATIVE_BASE': datetime.now(),
                                                                    "RETURN_AS_TIMEZONE_AWARE": True}, languages=[get_locale()])
        remind_at_utc = pendulum.instance(remind_at).in_tz('UTC')
        reminder = Reminder(user_id=current_user.id, remind_at=remind_at_utc.naive(), reminder_type=1, reminder_destination=post.id)
        db.session.add(reminder)
        db.session.commit()
        flash(_('Reminder added for %(when)s', when=str(remind_at)))
        return redirect(referrer())
    else:
        form.referrer.data = request.referrer
        return render_template('generic_form.html',
                               title=_('Creating a reminder about "%(post_title)s"', post_title=post.title),
                               form=form)


@bp.route('/post_reply/<int:post_reply_id>/reminder', methods=['GET', 'POST'])
@login_required
def post_reply_reminder(post_reply_id: int):
    post_reply = db.session.get(PostReply, post_reply_id) or abort(404)
    refuse_invisible(post_reply)
    if post_reply.community.id in communities_banned_from(current_user.id):
        abort(403)
    form = NewReminderForm()
    if form.validate_on_submit():
        remind_at = dateparser.parse(form.remind_at.data, settings={'RELATIVE_BASE': datetime.now(),
                                                                    "RETURN_AS_TIMEZONE_AWARE": True})
        remind_at_utc = pendulum.instance(remind_at).in_tz("UTC")
        reminder = Reminder(user_id=current_user.id, remind_at=remind_at_utc.naive(), reminder_type=2, reminder_destination=post_reply.id)
        db.session.add(reminder)
        db.session.commit()
        flash(_('Reminder added for %(when)s', when=str(remind_at)))
        # form.referrer.data is already referrer()'s second source (the field is named
        # `referrer`), and passing it as the default too would re-inject it unchecked.
        return redirect(referrer())
    else:
        form.referrer.data = request.referrer
        return render_template('generic_form.html',
                               title=_('Creating a reminder about comment by %(author)s on "%(post_title)s"',
                                       author=post_reply.author.display_name(),
                                       post_title=post_title_for(post_reply.post, current_user.id)),
                               form=form)


@bp.route('/post/<int:post_id>/bookmark', methods=['POST'])
@fragment_or_back(to_post)   # modern UI P1: a plain form POST goes back to the page
@login_required
def post_bookmark(post_id: int):
    refuse_invisible_ids(post_id=post_id)
    try:
        shared_post.bookmark_post(post_id, SRC_WEB)
    except NoResultFound:
        abort(404)

    return render_template('post/_add_remove_bookmark.html', post_id=post_id, action_type="add", item_type="post")


@bp.route('/post/<int:post_id>/remove_bookmark', methods=['POST'])
@fragment_or_back(to_post)   # modern UI P1: a plain form POST goes back to the page
@login_required
def post_remove_bookmark(post_id: int):
    refuse_invisible_ids(post_id=post_id)
    try:
        shared_post.remove_bookmark_post(post_id, SRC_WEB)
    except NoResultFound:
        abort(404)

    return render_template('post/_add_remove_bookmark.html', post_id=post_id, action_type="remove", item_type="post")


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/bookmark', methods=['POST'])
@fragment_or_back(to_comment)   # modern UI P1: a plain form POST goes back to the page
@login_required
def post_reply_bookmark(post_id: int, comment_id: int):
    refuse_invisible_ids(post_id=post_id, reply_id=comment_id)
    try:
        bookmark_reply(comment_id, SRC_WEB)
    except NoResultFound:
        abort(404)

    return render_template('post/_add_remove_bookmark.html', post_id=post_id, reply_id=comment_id,
                           action_type="add", item_type="reply")


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/remove_bookmark', methods=['POST'])
@fragment_or_back(to_comment)   # modern UI P1: a plain form POST goes back to the page
@login_required
def post_reply_remove_bookmark(post_id: int, comment_id: int):
    refuse_invisible_ids(post_id=post_id, reply_id=comment_id)
    try:
        remove_bookmark_reply(comment_id, SRC_WEB)
    except NoResultFound:
        abort(404)

    return render_template('post/_add_remove_bookmark.html', post_id=post_id, reply_id=comment_id,
                           action_type="remove", item_type="reply")


@bp.route('/post/<int:post_id>/report', methods=['GET', 'POST'])
@login_required
def post_report(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    form = ReportPostForm()
    if post.reports == -1:  # When a mod decides to ignore future reports, post.reports is set to -1
        flash(_('Moderators have already assessed reports regarding this post, no further reports are necessary.'),
              'warning')
    if form.validate_on_submit():
        if post.reports == -1:
            flash(_('Post has already been reported, thank you!'))
            return redirect(post.community.local_url())

        shared_post.report_post(post, form, SRC_WEB)
        flash(_('Post has been reported, thank you!'))
        return redirect(post.community.local_url())
    elif request.method == 'GET':
        form.report_remote.data = True

    return render_template('post/post_report.html', title=_('Report post'), form=form, post=post)


def flash_with_undo(message: str, unblock_url: str):
    """Flash `message` with an Undo button that posts to `unblock_url` and comes back to the page the block was made
    on. A block was one tap in a long menu with no way back except Settings > Blocks & Filters (the unblock routes
    check `redirect` with safe_redirect_target)."""
    back = request.headers.get('HX-Current-Url') or request.referrer or ''
    action = unblock_url + ('?' + urlencode({'redirect': back}) if back else '')
    flash(Markup('{message} <form method="post" action="{action}" class="d-inline"><input type="hidden" '
                 'name="csrf_token" value="{token}"><button type="submit" class="btn btn-link p-0 align-baseline">'
                 '{undo}</button></form>').format(message=message, action=action, token=generate_csrf(),
                                                   undo=_('Undo')))


@bp.route('/post/<int:post_id>/block_user', methods=['POST'])
@login_required
def post_block_user(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    existing = UserBlock.query.filter_by(blocker_id=current_user.id, blocked_id=post.author.id).first()
    if not existing:
        db.session.add(UserBlock(blocker_id=current_user.id, blocked_id=post.author.id))
        db.session.commit()
    flash_with_undo(_('%(name)s has been blocked.', name=post.author.user_name),
                    url_for('user.unblock_profile', actor=post.author.link()))
    cache.delete_memoized(blocked_users, current_user.id)

    if request.headers.get('HX-Request'):
        resp = make_response()
        curr_url = request.headers.get('HX-Current-Url') or ''

        if "/post/" in curr_url or ("/c/" in curr_url and "/p/" in curr_url):
            resp.headers['HX-Redirect'] = post.community.local_url()
        elif "/u/" in curr_url:
            resp.headers['HX-Redirect'] = url_for("main.index")
        else:
            resp.headers['HX-Redirect'] = curr_url

        return resp

    # todo: federate block to post author instance
    # task_selector()...

    return redirect(post.community.local_url())


@bp.route('/post/<int:post_id>/block_domain', methods=['POST'])
@login_required
def post_block_domain(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)

    # D1099. Only a link post has a domain. For any other kind `post.domain_id`
    # is None, and the INSERT below was `psycopg2.errors.NotNullViolation: null
    # value in column "domain_id" of relation "domain_block" violates not-null
    # constraint` -- measured, a 500 rather than a refusal. `post.domain.name`
    # in the flash below is the same miss one line further on.
    if post.domain_id is None:
        abort(404)

    existing = DomainBlock.query.filter_by(user_id=current_user.id, domain_id=post.domain_id).first()
    if not existing:
        db.session.add(DomainBlock(user_id=current_user.id, domain_id=post.domain_id))
        db.session.commit()
        cache.delete_memoized(blocked_domains, current_user.id)
    flash_with_undo(_('Posts linking to %(name)s will be hidden.', name=post.domain.name),
                    url_for('domain.domain_unblock', domain_id=post.domain_id))

    if request.headers.get('HX-Request'):
        resp = make_response()
        curr_url = request.headers.get('HX-Current-Url') or ''

        if "/post/" in curr_url or ("/c/" in curr_url and "/p/" in curr_url):
            resp.headers['HX-Redirect'] = url_for("main.index")
        else:
            resp.headers['HX-Redirect'] = curr_url

        return resp

    return redirect(post.community.local_url())


@bp.route('/post/<int:post_id>/block_community', methods=['POST'])
@login_required
def post_block_community(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    existing = CommunityBlock.query.filter_by(user_id=current_user.id, community_id=post.community_id).first()
    if not existing:
        db.session.add(CommunityBlock(user_id=current_user.id, community_id=post.community_id))
        db.session.commit()
        cache.delete_memoized(blocked_communities, current_user.id)
    flash_with_undo(_('Posts in %(name)s will be hidden.', name=post.community.display_name()),
                    url_for('user.user_community_unblock', community_id=post.community_id))

    if request.headers.get('HX-Request'):
        resp = make_response()
        curr_url = request.headers.get('HX-Current-Url') or ''
        redir_home = ["/c/", "/post/"]

        if any(found_str in curr_url for found_str in redir_home):
            resp.headers['HX-Redirect'] = url_for("main.index")
        else:
            resp.headers['HX-Redirect'] = curr_url

        return resp

    return redirect(post.community.local_url())


@bp.route('/post/<int:post_id>/block_instance', methods=['POST'])
@login_required
def post_block_instance(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)

    # D1101. `block_remote_instance` refuses the caller's own instance (their home domain's) with its own flash,
    # and the success flash then contradicted it. A post with no instance at all was worse: `post.instance.domain`
    # on None, and the INSERT one level down has the same not-null column D1099 hit.
    if post.instance_id is None or post.instance_id == current_user.instance_id:
        abort(404)

    block_remote_instance(post.instance_id, SRC_WEB)
    flash_with_undo(_('Content from %(name)s will be hidden.', name=post.instance.domain),
                    url_for('instance.instance_unblock', instance_id=post.instance_id))

    if request.headers.get('HX-Request'):
        resp = make_response()
        curr_url = request.headers.get('HX-Current-Url') or ''

        if post.instance.domain in curr_url or "/post/" in curr_url or ("/c/" in curr_url and "/p/" in curr_url):
            resp.headers["HX-Redirect"] = url_for("main.index")
        else:
            resp.headers["HX-Redirect"] = curr_url

        return resp

    return redirect(post.community.local_url())


@bp.route('/post/<int:post_id>/mea_culpa', methods=['GET', 'POST'])
@login_required
def post_mea_culpa(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)

    # D1097. There was NO authorization here at all. "I changed my mind" is
    # the author admitting a mistake in their own post -- it marks the post
    # and turns its comments off -- and any logged-in account could do it to
    # anybody's post, silencing the conversation under it. Measured:
    # `PROBE al1 stranger mea_culpa: 302 | mea_culpa now=True
    # comments_enabled=False`.
    if post.user_id != current_user.id:
        abort(401)

    form = MeaCulpaForm()
    if form.validate_on_submit():
        post.comments_enabled = False
        post.mea_culpa = True
        post.community.last_active = utcnow()
        post.last_active = utcnow()
        db.session.commit()
        return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id))

    return render_template('post/post_mea_culpa.html', title=_('I changed my mind'), form=form, post=post)


# D1021. POST-only, for the reason recorded as D955, D976 and D987: this
# function has no form and acts on whichever method arrives, and
# login_required validates CSRF only for POST. As a GET link, a moderator who
# loaded <img src="/post/5/sticky/yes"> stickied that post in their community
# -- the community-level twin of the instance-wide action D987 fixed, left
# behind because the D989 ratchet's detector looks for db.session writes in
# the function body and this one's write is inside sticky_post().
@bp.route('/post/<int:post_id>/sticky/<mode>', methods=['POST'])
@login_required
def post_sticky(post_id: int, mode):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible_unless_moderating(post)
    if post.community.is_moderator(current_user) or user_access('moderate all communities', current_user.get_id(), on=post):
        shared_post.sticky_post(post.id, mode == 'yes', SRC_WEB)
    if mode == 'yes':
        flash(_('%(name)s has been stickied.', name=post_title_for(post, current_user.id)))
    else:
        flash(_('%(name)s has been un-stickied.', name=post_title_for(post, current_user.id)))
    return redirect(referrer(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id)))


# POST only, for the reason recorded as D955 and D976: this function has no form
# and acts on whichever method arrives, and login_required validates CSRF only
# for POST. As a GET link, an administrator who loaded
# <img src="/post/5/instance_sticky/yes"> from anywhere stickied that post
# across the whole instance. The template posts it through the
# `confirm_first send_post` pattern, which attaches the token.
@bp.route('/post/<int:post_id>/instance_sticky/<mode>', methods=['POST'])
@login_required
def post_instance_sticky(post_id: int, mode):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible_unless_moderating(post)
    
    if user_access('feature instance-wide', current_user.get_id()):
        if mode == 'yes':
            post.instance_sticky = True
            flash(_('%(name)s has been stickied to the instance.', name=post_title_for(post, current_user.id)))
        else:
            post.instance_sticky = False
            flash(_('%(name)s has been un-stickied from the instance.', name=post_title_for(post, current_user.id)))
        
        cache.delete_memoized(instance_sticky_posts)
        cache.delete_memoized(instance_sticky_post_ids)
        db.session.commit()
    
    return redirect(referrer(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id)))


@bp.route('/post/<int:post_id>/site_hide', methods=['GET', 'POST'])
@login_required
def post_site_hide(post_id: int):
    """Hide a post from the whole site without deleting it (app.shared.site_hidden): who may is asked of the post's
    community's domain and of its author; anyone else is answered 403. Shown again from the admin list of hidden posts."""
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible_unless_moderating(post)
    if not site_hidden.may_hide(current_user, post):
        abort(403)
    form = SiteHideForm()
    if form.validate_on_submit():
        site_hidden.hide(post, current_user, form.reason.data)
        flash(_('The post is hidden from the whole site. It can be shown again from the list of hidden posts.'))
        return redirect(url_for('activitypub.community_profile', actor=post.community.link()))
    return render_template('generic_form.html', title=_('Hide this post from the whole site?'), form=form)


@bp.route('/post/<int:post_id>/hide/<mode>', methods=['POST'])
@login_required
def post_hide(post_id: int, mode):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    shared_post.hide_post(post.id, mode == 'yes', SRC_WEB)

    # todo: remove post.id from redis cache used by get_deduped_post_ids() if "result_id" is in referrer()
    
    if mode == 'yes':
        flash(_('%(name)s has been hidden.', name=post.title))
    else:
        flash(_('%(name)s has been un-hidden.', name=post.title))
    return redirect(referrer())


@bp.route('/post/<int:post_id>/set_flair', methods=['GET', 'POST'])
@login_required
def post_set_flair(post_id):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    if post.user_id == current_user.id or post.community.is_moderator(current_user) or user_access('moderate all communities', current_user.get_id(), on=post):

        # D1090. This branch WRITES -- it resets the post's flair and its
        # nsfw / nsfl / ai_generated marks from `request.form`, which a GET
        # does not carry -- and the route accepts GET, so a GET with this one
        # header cleared all four. Measured: `PROBE aj1 GET set_flair
        # status=200 | nsfw now=False | flair now=[]`, against a post that
        # went in marked nsfw and flaired. GET still renders the form below.
        # D1091: `HX-Current-Url` is read straight into `in` tests, so a
        # request without it was `TypeError: argument of type 'NoneType' is
        # not iterable` rather than a page.
        if request.headers.get("HX-Request") and request.method == 'POST':
            curr_url = request.headers.get("HX-Current-Url") or ''
            flair_sent = []

            # A field is whatever the caller sends: `flair-abc`, or an id past the column's range, was a 500 here
            # (ValueError, then a DataError). Only ids that could name a flair are looked up; the community's own
            # flair is still the only kind applied, below.
            for field in request.form:
                flair_id = field.partition("flair-")[2] if field.startswith("flair-") else ''
                if flair_id.isascii() and flair_id.isdigit() and 0 < int(flair_id) < 2 ** 31:
                    flair_sent.append(int(flair_id))

            flair_objs = [db.session.get(CommunityFlair, flair_id) for flair_id in flair_sent]
            comm_flair = CommunityFlair.query.filter(CommunityFlair.community_id == post.community_id).\
                order_by(CommunityFlair.flair).all()

            # flair from another community is ignored (app.shared.post.apply_post_labels writes and records it)
            shared_post.apply_post_labels(post, current_user, request.form.get('nsfw') == '1',
                                          request.form.get('nsfl') == '1', request.form.get('ai_generated') == '1',
                                          [flair for flair in flair_objs if flair in comm_flair])

            if "/c/" in curr_url and "/p/" not in curr_url:
                show_post_community = False
            else:
                show_post_community = True

            if "/post/" in curr_url or ("/c/" in curr_url and "/p/" in curr_url):
                resp = make_response()
                resp.headers["HX-Redirect"] = curr_url
                return resp

            return render_template("post/_post_teaser.html", post=post, show_post_community=show_post_community)

        form = FlairPostForm()
        flair_choices = flair_for_form(post.community.id)
        if len(flair_choices):
            form.flair.choices = select_choices(flair_choices)

        if form.validate_on_submit():
            shared_post.apply_post_labels(post, current_user, form.nsfw.data, form.nsfl.data, form.ai_generated.data,
                                          flair_from_form(form.flair.data))
            return redirect(url_for('activitypub.community_profile', actor=post.community.link()))
        form.referrer.data = referrer()
        form.flair.data = [flair.id for flair in post.flair]
        form.nsfw.data = post.nsfw
        form.nsfl.data = post.nsfl
        form.ai_generated.data = post.ai_generated
        return render_template('generic_form.html', form=form,
                               title=_('Set flair for %(post_title)s', post_title=post.title))
    else:
        abort(401)


@bp.route('/post/<int:post_id>/get_flair', methods=['GET'])
@login_required
def post_flair_list(post_id):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    if post.user_id == current_user.id or post.community.is_moderator(current_user) or user_access('moderate all communities', current_user.get_id(), on=post):
        # D1091. Measured: `TypeError: argument of type 'NoneType' is not
        # iterable` (app/post/routes.py:1736) for a request without the
        # header -- a 500 in place of the fragment.
        curr_url = request.headers.get("HX-Current-Url") or ''
        if "/post/" in curr_url or ("/c/" in curr_url and "/p/" in curr_url):
            post_preview = False
        else:
            post_preview = True

        flair_choices = flair_for_form(post.community.id)
        if not flair_choices:
            flair_objs = None   # the NSFW/NSFL/AI checkboxes are still offered
        else:
            flair_objs = [db.session.get(CommunityFlair, choice[0]) for choice in flair_choices]

        post_flair = [flair.id for flair in post.flair]

        return render_template('post/_flair_choices.html', post_id=post.id, post_preview=post_preview,
                               flair_objs=flair_objs, post_flair=post_flair, post=post)
    else:
        abort(401)


@bp.route('/post/<int:post_id>/approve', methods=['POST'])
@fragment_or_back('/admin/content')   # modern UI: a plain form POST goes back to the queue
@login_required
def post_approve(post_id):
    post = db.session.get(Post, post_id) or abort(404)
    if not user_access('moderate all communities', current_user.get_id(), on=post):
        return redirect(url_for('auth.permission_denied'))
    refuse_invisible_unless_moderating(post)
    # only a post held for review is published here: one already published, or deleted, would be federated again
    if post.deleted or post.status != POST_STATUS_REVIEWING:
        abort(404)
    post.status = POST_STATUS_PUBLISHED
    post.posted_at = utcnow()
    post.author.ban_posts = False
    db.session.commit()

    # Federate post
    task_selector('make_post', post_id=post.id)

    notify_about_post(post)
    post_published(post)   # connected accounts: the author's choices go now

    return _('Done')


@bp.route('/post/<int:post_id>/lock/<mode>', methods=['POST'])
@login_required
def post_lock(post_id: int, mode):
    refuse_invisible_unless_moderating(db.session.get(Post, post_id) or abort(404))
    shared_post.lock_post(post_id, mode == 'yes', SRC_WEB)
    return redirect(referrer(url_for('activitypub.post_ap', post_id=post_id)))


@bp.route('/post/<int:post_id>/<int:post_reply_id>/lock/<mode>', methods=['POST'])
@login_required
def post_reply_lock(post_id: int, post_reply_id: int, mode):
    refuse_invisible_unless_moderating(db.session.get(Post, post_id) or abort(404))
    refuse_invisible_unless_moderating(db.session.get(PostReply, post_reply_id) or abort(404))
    lock_post_reply(post_reply_id, mode == 'yes', SRC_WEB)
    return redirect(referrer(url_for('activitypub.post_ap', post_id=post_id, _anchor=f'comment_{post_reply_id}')))


@bp.route('/post/<int:post_id>/<int:post_reply_id>/collapse/<mode>', methods=['POST'])
@login_required
def post_reply_collapse(post_id: int, post_reply_id: int, mode):
    refuse_invisible_ids(post_id=post_id, reply_id=post_reply_id)
    set_collapse_post_reply(post_reply_id, mode == 'yes', SRC_WEB)
    return redirect(referrer(url_for('activitypub.post_ap', post_id=post_id, _anchor=f'comment_{post_reply_id}')))


@bp.route('/post/<int:post_id>/move', methods=['GET', 'POST'])
@login_required
def post_move(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    if current_user.id == post.user_id or post.community.is_moderator(current_user) or (post.community.is_local() and user_access('moderate all communities', current_user.get_id(), on=post)):
        form = MovePostForm()
        if form.validate_on_submit():
            search = form.which_community.data.lower().strip()
            if '@' not in search:
                search += f'@{current_app.config["SERVER_NAME"]}'
            community = search_for_community(f'!{search}', allow_fetch=False)
            if community:
                shared_post.move_post(post_id, community.id, SRC_WEB)
            else:
                flash(_('Could not find that community.'), 'error')
            return redirect(url_for('activitypub.post_ap', post_id=post_id))
        else:
            return render_template('post/post_move.html', title=_('Move "%(post_title)s"', post_title=post.title), form=form, post=post)
    else:
        abort(403)


@bp.route("/post/search_community_suggestions", methods=['POST'])
@login_required
def post_search_community_suggestions():
    # D1111. D998's shape at the other end of the same form: the fallback
    # search below matched on name and `ap_id` with only `banned == False`, so
    # it named PRIVATE communities -- to anyone, since the route carried no
    # decorator either. Measured: `PROBE ap1 anonymous suggestions: 200 |
    # private named: True | public named: True`. A private community's
    # EXISTENCE is what its membership is meant to withhold.
    q = request.form.get("which_community") or request.form.get("community") or ""
    q = q.lower()

    if not q or len(q) < 2:
        return ""

    joined = shown_here(joined_communities(current_user.get_id()))   # follow-up F6
    moderating = shown_here(moderating_communities(current_user.get_id()))
    comms = []
    already_added = set()
    
    for c in moderating:
        if c.id not in already_added:
            if (c.ap_id and q in c.ap_id) or q in c.lemmy_link().lower():
                comms.append(c.lemmy_link().replace('!', ''))
            already_added.add(c.id)

    for c in joined:
        if c.id not in already_added:
            if (c.ap_id and q in c.ap_id) or q in c.lemmy_link().lower():
                comms.append(c.lemmy_link().replace('!', ''))
            already_added.add(c.id)

    if len(comms) < 10:
        search_pattern = f"%{q}%"
        visible_private = community_membership_private(current_user.id)
        db_comms = db.session.query(Community).filter(
            Community.banned == False,
            or_(Community.private == False, Community.id.in_(visible_private)),
            Community.id.not_in(already_added),
            or_(
                Community.ap_id.ilike(search_pattern),
                Community.name.ilike(search_pattern)
            )
        ).order_by(Community.title).limit(10 - len(comms)).all()

        for c in db_comms:
            comms.append(c.lemmy_link().replace('!', ''))

    # D1375. `c` is `community.lemmy_link()`, which is built from the community's
    # `name` and `ap_domain` -- neither restricted for a REMOTE community, because
    # `actor_name_from_ap` strips the peer's `preferredUsername` and cuts it to the
    # column and does not filter it. This string never goes through Jinja, so a name
    # carrying `'><img src=x onerror=alert(1)>` left the attribute and landed in the
    # DOM that htmx swaps this response into. The sibling endpoints in
    # app/main/routes.py and app/community/routes.py had the same hole.
    return "".join(f"<option value='{escape(c)}'>" for c in comms)


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/report', methods=['GET', 'POST'])
@login_required
def post_reply_report(post_id: int, comment_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    post_reply = db.session.get(PostReply, comment_id) or abort(404)
    refuse_invisible(post_reply)

    # D1077's family. The report is filed against `post_reply` and routed to
    # `post.community`'s moderators, so a mismatch sends a community a report
    # about content that is not theirs.
    if post_reply.post_id != post.id:
        abort(404)

    # The report page names the post it is about, so a non-member learned a
    # private community's post title from it. Measured: `PROBE ae5 status: 200
    # | title visible: True`.
    refuse_private_community(post)

    form = ReportPostForm()

    if post_reply.reports == -1:  # When a mod decides to ignore future reports, post_reply.reports is set to -1
        flash(_('Moderators have already assessed reports regarding this comment, no further reports are necessary.'),
              'warning')

    if form.validate_on_submit():
        if post_reply.reports == -1:
            flash(_('Comment has already been reported, thank you!'))
            return redirect(post.community.local_url())

        report_reply(post_reply, form, SRC_WEB)

        flash(_('Comment has been reported, thank you!'))
        return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id))
    elif request.method == 'GET':
        form.report_remote.data = True

    return render_template('post/post_reply_report.html', title=_('Report comment'), form=form, post=post,
                           post_reply=post_reply)


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/block_user', methods=['POST'])
@login_required
def post_reply_block_user(post_id: int, comment_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    post_reply = db.session.get(PostReply, comment_id) or abort(404)
    refuse_invisible(post_reply)

    # D1077's family. The block is the caller's own, but the redirect below
    # compares `post_reply.author` with `post.author`, so a mismatched pair
    # sent them somewhere unrelated to either.
    if post_reply.post_id != post.id:
        abort(404)

    existing = UserBlock.query.filter_by(blocker_id=current_user.id, blocked_id=post_reply.author.id).first()
    if not existing:
        db.session.add(UserBlock(blocker_id=current_user.id, blocked_id=post_reply.author.id))
        db.session.commit()
    flash_with_undo(_('%(name)s has been blocked.', name=post_reply.author.user_name),
                    url_for('user.unblock_profile', actor=post_reply.author.link()))
    cache.delete_memoized(blocked_users, current_user.id)

    if request.headers.get('HX-Request'):
        resp = make_response()
        curr_url = request.headers.get('HX-Current-Url') or ''

        if "/post/" in curr_url or ("/c/" in curr_url and "/p/" in curr_url):
            if post_reply.author.id != post.author.id:
                resp.headers['HX-Redirect'] = post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id)
            else:
                resp.headers['HX-Redirect'] = post.community.local_url()
        elif "/u/" in curr_url:
            resp.headers['HX-Redirect'] = url_for("main.index")
        else:
            resp.headers['HX-Redirect'] = curr_url

        return resp

    # todo: federate block to post_reply author instance

    return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id))


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/block_instance', methods=['POST'])
@login_required
def post_reply_block_instance(post_id: int, comment_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    post_reply = db.session.get(PostReply, comment_id) or abort(404)
    refuse_invisible(post_reply)
    if post_reply.post_id != post.id:  # D1077's family: the post gate means nothing for an unrelated post id
        abort(404)

    # D1101's twin. The caller's own instance is refused, not announced as hidden; a reply with no instance was
    # `AttributeError` on `post_reply.instance.domain`.
    if post_reply.instance_id is None or post_reply.instance_id == current_user.instance_id:
        abort(404)

    block_remote_instance(post_reply.instance_id, SRC_WEB)
    flash_with_undo(_('Content from %(name)s will be hidden.', name=post_reply.instance.domain),
                    url_for('instance.instance_unblock', instance_id=post_reply.instance_id))

    if request.headers.get('HX-Request'):
        resp = make_response()
        curr_url = request.headers.get('HX-Current-Url') or ''

        if post_reply.instance.domain in curr_url:
            resp.headers["HX-Redirect"] = url_for("main.index")
        elif "/post/" in curr_url or ("/c/" in curr_url and "/p/" in curr_url):
            if post.instance_id == post_reply.instance_id:
                resp.headers["HX-Redirect"] = url_for("main.index")
            else:
                resp.headers["HX-Redirect"] = curr_url
        else:
            resp.headers["HX-Redirect"] = curr_url

        return resp
    post = db.session.get(Post, post_id)
    return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post_id))


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/distinguish', methods=['POST'])
@login_required
def post_reply_distinguish(post_id: int, comment_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    post_reply = db.session.get(PostReply, comment_id) or abort(404)
    refuse_invisible(post_reply)

    # D1120. D1077's twelfth site. The moderator test is made against
    # `post.community` and the flag is set on `post_reply`, so a moderator of
    # one community could mark their own comment in ANOTHER -- a private one,
    # in the measurement -- as speaking for that community's moderators.
    # Measured: `PROBE aq2 distinguish across communities: 302 |
    # distinguished now=True`.
    if post_reply.post_id != post.id:
        abort(404)

    if (post.community.is_moderator() or post.community.is_owner()) and current_user.id == post_reply.user_id:
        if post_reply.distinguished:
            post_reply.distinguished = False
        else:
            post_reply.distinguished = True
        db.session.commit()
        return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id))
    else:
        abort(401)


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/source/<state>', methods=['GET'])
@login_required
def post_reply_source(post_id: int, comment_id: int, state: str):
    # This should just be accessed by htmx
    if not request.headers.get('HX-Request'):
        abort(400)
    
    post_reply = db.session.get(PostReply, comment_id)

    # D1112's twin: the same two misses on the comment side.
    if post_reply is not None and (post_reply.body is None or
                                   not can_view_private(post_reply.community) or
                                   not can_view(post_reply, current_user.get_id())):
        post_reply = None

    if not post_reply or state not in ['show', 'hide'] or (post_reply.deleted and not user_access('administer all communities', current_user.get_id(), on=post_reply)):
        reply_body = markdown_to_html(_("Something went wrong and a comment could not be found."))
        
        return render_template("post/_post_reply_source_swap.html", reply_body=reply_body, state="hide",
                               comment_id=comment_id, post_id=post_id)
    
    if state == "show":
        reply_body = '<pre><code>' + str(escape(post_reply.body)) + '</code></pre>'
        
        return render_template("post/_post_reply_source_swap.html", reply_body=reply_body, state="show",
                               comment_id=comment_id, post_id=post_id)
    
    elif state == "hide":
        reply_body = post_reply.body_html

        return render_template("post/_post_reply_source_swap.html", reply_body=reply_body, state="hide",
                               comment_id=comment_id, post_id=post_id)


@bp.route("/post/<int:post_id>/comment/<int:comment_id>/edit_inline", methods=["GET", "POST"])
@login_required
def post_reply_edit_inline(post_id: int, comment_id: int):
    # This should be an htmx request, if not, redirect to the old form (v1.8.10 built the redirect and dropped it)
    if not request.headers.get('HX-Request'):
        return redirect(url_for('post.post_reply_edit', post_id=post_id, comment_id=comment_id))

    # as the full edit page: hidden or unviewable content is 404, and the comment must be the post's (D1077)
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    post_reply = db.session.get(PostReply, comment_id) or abort(404)
    refuse_invisible(post_reply)
    if post_reply.post_id != post.id:
        abort(404)
    form = EditReplyForm()
    form.language_id.choices = select_choices(languages_for_form())
    
    # Ensure it is the author making the edit
    if post_reply.user_id == current_user.id:
        if form.validate_on_submit():
            # Edit was submitted
            edit_reply(form, post_reply, post, SRC_WEB, in_line=True)
            return render_template("post/post_reply_edit_inline.html",
                                   form=form,
                                   markdown_editor=current_user.markdown_editor,
                                   post=post,
                                   post_reply=post_reply,
                                   editing=False)
        else:
            if request.args.get('cancelled', False):
                # Edit was cancelled
                editing = False
            else:
                # Edit is requested, get the form and populate it
                editing = True
                form.body.data = post_reply.body
                # a new dict: render_kw is the form class's own, shared by every form made from it
                form.body.render_kw = {**(form.body.render_kw or {}), 'id': f"reply_body_{post_reply.id}"}
                form.notify_author.data = post_reply.notify_author
                form.language_id.data = post_reply.language_id
                form.distinguished.data = post_reply.distinguished
                if not post.community.is_moderator() and not post.community.is_owner() and not user_access('moderate all communities', current_user.get_id(), on=post):
                    form.distinguished.render_kw = {'disabled': True}
            
            return render_template("post/post_reply_edit_inline.html",
                                   form=form,
                                   markdown_editor=current_user.markdown_editor,
                                   post=post,
                                   post_reply=post_reply,
                                   editing=editing)
    else:
        abort(401)


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/edit', methods=['GET', 'POST'])
@login_required
def post_reply_edit(post_id: int, comment_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    post_reply = db.session.get(PostReply, comment_id) or abort(404)
    refuse_invisible(post_reply)

    # D1077's family. Authorization here IS on the reply (`post_reply.user_id
    # == current_user.id`), but `edit_reply` is handed both objects and the
    # redirect afterwards uses the post from the URL.
    if post_reply.post_id != post.id:
        abort(404)
    if post_reply.parent_id:
        comment = db.session.get(PostReply, post_reply.parent_id) or abort(404)
    else:
        comment = None
    form = EditReplyForm()
    form.language_id.choices = select_choices(languages_for_form())
    if post_reply.user_id == current_user.id:
        if form.validate_on_submit():
            edit_reply(form, post_reply, post, SRC_WEB)
            return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id))
        else:
            form.body.data = post_reply.body
            form.notify_author.data = post_reply.notify_author
            form.language_id.data = post_reply.language_id
            form.distinguished.data = post_reply.distinguished
            if not post.community.is_moderator() and not post.community.is_owner() and not user_access('moderate all communities', current_user.get_id(), on=post):
                form.distinguished.render_kw = {'disabled': True}
            return render_template('post/post_reply_edit.html', title=_('Edit comment'), form=form, post=post,
                                   post_reply=post_reply,
                                   comment=comment, markdown_editor=current_user.markdown_editor,
                                   community=post.community,
                                   SUBSCRIPTION_OWNER=SUBSCRIPTION_OWNER, SUBSCRIPTION_MODERATOR=SUBSCRIPTION_MODERATOR,
                                   inoculation=inoculation[randint(0, len(inoculation) - 1)] if g.site.show_inoculation_block else None,
                                   )
    else:
        abort(401)


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/delete', methods=['GET', 'POST'])
@login_required
def post_reply_delete(post_id: int, comment_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible_unless_moderating(post)
    post_reply = db.session.get(PostReply, comment_id) or abort(404)
    refuse_invisible_unless_moderating(post_reply)

    # D1077's second site. Here the mismatch was caught one level down --
    # `delete_reply` raises `Exception: Does not have permission`, measured --
    # so this was a 500 rather than a cross-community deletion. The route
    # should not be relying on the helper to notice that its own two ids
    # disagree.
    if post_reply.post_id != post.id:
        abort(404)

    community = post.community

    form = ConfirmationMultiDeleteForm()

    if not (community.is_moderator() or community.is_owner() or user_access('remove and restore content', current_user.get_id(), on=community)):
        form.also_delete_replies.label = Label(field_id="also_delete_replies",
                                               text=_("Delete all my comments in this chain"))

    if post_reply.user_id == current_user.id or community.is_moderator() or community.is_owner() or user_access('remove and restore content', current_user.get_id(), on=community):
        if form.validate_on_submit():
            if form.also_delete_replies.data:
                num_deleted = 0
                # Find all the post_replys that have the same IDs in the path. NB the @>
                child_post_ids = db.session.execute(
                    text('select id from "post_reply" where path @> ARRAY[:parent_path]'),
                    {'parent_path': post_reply.path}).scalars()
                for child_post_id in child_post_ids:
                    if child_post_id != 0:
                        reply = db.session.get(PostReply, child_post_id) or abort(404)

                        if reply.user_id == current_user.id:
                            # User is deleting their own reply
                            delete_reply(reply.id, SRC_WEB, None)
                        elif post.community.is_moderator() or user_access('remove and restore content', current_user.get_id(), on=post):
                            # Moderator or admin is deleting the reply
                            if form.reason.data:
                                reason = 'Deleted by mod: ' + form.reason.data
                            else:
                                reason = 'Deleted by mod'
                            mod_remove_reply(reply.id, reason, SRC_WEB, None)
                        num_deleted += 1
            else:
                num_deleted = 0
                if post_reply.user_id == current_user.id:
                    # User is deleting their own reply
                    delete_reply(post_reply.id, SRC_WEB, None)
                    num_deleted = 1
                else:
                    # Moderator or admin is deleting the reply: the check above let nobody else this far
                    if form.reason.data:
                        reason = 'Deleted by mod: ' + form.reason.data
                    else:
                        reason = 'Deleted by mod'
                    mod_remove_reply(post_reply.id, reason, SRC_WEB, None)
                    num_deleted = 1
            if num_deleted > 0:
                flash(_('Deleted %(num_deleted)s comments.', num_deleted=num_deleted))
            return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id, _anchor=f'comment_{comment_id}'))
        else:
            return render_template('generic_form.html', title=_('Are you sure you want to delete this comment?'),
                                   form=form)
    else:
        abort(403)


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/restore', methods=['POST'])
@login_required
def post_reply_restore(post_id: int, comment_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible_unless_moderating(post)
    post_reply = db.session.get(PostReply, comment_id) or abort(404)
    refuse_invisible_unless_moderating(post_reply)

    # D1077. Both ids come from the URL and nothing tied them together, while
    # every authorization test below is made against `post.community` -- so a
    # moderator of ANY community could restore a reply in another one by
    # pairing their own post id with its comment id, undoing that community's
    # moderator's removal. Measured: a moderator of 'mine' restored a deleted
    # reply in 'theirs'. Fact 447's shape, third time in this campaign after
    # D1010 and D1029.
    if post_reply.post_id != post.id:
        abort(404)

    if post_reply.user_id == current_user.id or shared_post.can_mod_post(post, current_user, 'remove and restore content'):
        if post_reply.deleted_by == post_reply.user_id:
            was_mod_deletion = False
        elif shared_post.can_mod_post(post, current_user, 'remove and restore content'):
            was_mod_deletion = True
        else:
            abort(403)  # D421: an author may not undo a moderator's removal
        post_reply.deleted = False
        post_reply.deleted_by = None
        if not post_reply.author.bot:
            post.reply_count += 1
        post_reply.author.post_reply_count += 1
        if post_reply.path and len(post_reply.path) > 1:
            db.session.execute(text('update post_reply set child_count = child_count + 1 where id in :parents'),
                               {'parents': tuple(post_reply.path[:-1])})
        db.session.commit()
        flash(_('Comment restored.'))

        # Federate un-delete (E9: not to a local community's followers for a followers-only reply, which never
        # reached them; a remote community, its home, is still sent it -- R-a)
        if not post.community.local_only and (is_open(post_reply) or not post.community.is_local()):
            delete_json = {
                "actor": current_user.public_url(),
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
                "object": {
                    'id': activity_id('delete', current_user),
                    'type': 'Delete',
                    'actor': current_user.public_url(),
                    'audience': post.community.public_url(),
                    'to': [post.community.public_url(), 'https://www.w3.org/ns/activitystreams#Public'],
                    'published': ap_datetime(utcnow()),
                    'cc': [
                        current_user.followers_url()
                    ],
                    'object': post_reply.ap_id,
                    'uri': post_reply.ap_id,
                },
                "cc": [post.community.public_url()],
                "audience": post.community.public_url(),
                "type": "Undo",
                "id": activity_id('undo', current_user)
            }
            if was_mod_deletion:
                delete_json['object']['summary'] = "Deleted by mod"

            if not post.community.is_local():  # this is a remote community, send it to the instance that hosts it
                if not was_mod_deletion or (was_mod_deletion and post.community.is_moderator(current_user)):
                    send_post_request(post.community.ap_inbox_url, delete_json, current_user.private_key,
                                      current_user.public_url() + '#main-key')


            else:  # local community - send it to followers on remote instances
                announce = {
                    "id": activity_id('announce', post.community),
                    "type": 'Announce',
                    "to": [
                        "https://www.w3.org/ns/activitystreams#Public"
                    ],
                    "actor": post.community.public_url(),
                    "cc": [
                        post.community.ap_followers_url
                    ],
                    '@context': default_context(),
                    'object': delete_json
                }

                for instance in post.community.following_instances():
                    if instance.inbox and not current_user.has_blocked_instance(instance.id) and not instance_banned(
                            instance.domain):
                        send_to_remote_instance(instance.id, post.community.id, announce)

        if post_reply.user_id != current_user.id:
            add_to_modlog('restore_post_reply', actor=current_user, target_user=post_reply.author,
                          community=post.community, post=post_reply.post, reply=post_reply,
                          link_text=f'comment on {shorten_string(post.title)}',
                          link=f'post/{post.id}#comment_{post_reply.id}')

    return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id))


@bp.route('/post/<int:post_id>/comment/<int:comment_id>/purge', methods=['POST'])
@login_required
def post_reply_purge(post_id: int, comment_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible_unless_moderating(post)
    post_reply = db.session.get(PostReply, comment_id) or abort(404)
    refuse_invisible_unless_moderating(post_reply)

    # D1077's family, tenth site: the permission below is tested against
    # `post.community` and the row deleted is `post_reply`. Purging is the one
    # deletion that cannot be undone.
    if post_reply.post_id != post.id:
        abort(404)

    if not post_reply.deleted:
        abort(404)
    if shared_reply.may_purge_reply(post_reply, current_user):   # Lemmy's admin/purge/comment asks the same
        if not post_reply.has_replies():
            shared_reply.purge_reply(post_reply)
            flash(_('Comment purged.'))
        else:
            flash(_('Comments that have been replied to cannot be purged.'))
    else:
        abort(401)

    return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id))


@bp.route('/post/<int:post_id>/notification', methods=['POST'])  # POST only: CSRF (D994 sibling)
@fragment_or_back(to_post)   # modern UI P1: a plain form POST goes back to the page
@login_required
def post_notification(post_id: int):
    refuse_invisible_ids(post_id=post_id)
    try:
        return shared_post.subscribe_post(post_id, None, SRC_WEB)
    except NoResultFound:
        abort(404)


@bp.route('/post/<int:post_id>/mute', methods=['POST'])  # POST only: CSRF
@login_required
def post_thread_mute(post_id: int):
    """R4: the post's thread muted, or unmuted, for the person's notifications (app.shared.post.mute_thread): the toggle
    beside the replies bell, swapped in place by htmx, or back to the post without it."""
    refuse_invisible_ids(post_id=post_id)
    post = Post.query.filter_by(id=post_id, deleted=False).first()
    if post is None or not can_view(post, current_user.id) or not can_view_private(post.community):
        abort(404)
    shared_post.mute_thread(current_user.id, post, not post.thread_muted_by(current_user.id))
    if request.headers.get('HX-Request'):
        return render_template('post/_post_thread_mute_toggle.html', post=post)
    return redirect(url_for('activitypub.post_ap', post_id=post.id))


@bp.route('/post_reply/<int:post_reply_id>/notification', methods=['POST'])  # POST only: CSRF (D994 sibling)
@fragment_or_back(to_reply)   # modern UI P1: a plain form POST goes back to the page
@login_required
def post_reply_notification(post_reply_id: int):
    refuse_invisible_ids(reply_id=post_reply_id)
    try:
        return subscribe_reply(post_reply_id, None, SRC_WEB)
    except NoResultFound:
        abort(404)


@bp.route('/post/<int:post_id>/cross_posts', methods=['GET'])
@login_required_if_private_instance
@check_anoobis
def post_cross_posts(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    if post.cross_posts:
        cross_posts = without_local_only(Post.query.filter(Post.id.in_(post.cross_posts), visible_to_clause(
            Post, current_user.id if current_user.is_authenticated else None)), Post)
        return render_template('post/post_cross_posts.html', cross_posts=cross_posts)
    else:
        abort(404)


@bp.route('/post/<int:post_id>/block_image', methods=['GET', 'POST'])
@login_required
@permission_required('change instance settings')
def post_block_image(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible_unless_moderating(post)
    if post.type == POST_TYPE_IMAGE:
        form = ConfirmationForm()
        if form.validate_on_submit():
            hash = retrieve_image_hash(post.url)
            if hash:
                file_name = str(furl(post.url).path).split('/')
                file_name = file_name[-1]
                blocked_image = BlockedImage(hash=hash, file_name=file_name,
                                             note=shorten_string(post_title_for(post, current_user.id)))
                db.session.add(blocked_image)
                db.session.commit()

                flash(_('Image blocked. Now delete matching posts.'))
                return redirect(url_for('post.post_block_image_purge_posts', post_id=post_id,
                                        referrer=request.form.get('referrer')))

        else:
            form.referrer.data = referrer()
            return render_template('generic_form.html',
                                   title=_('Are you sure you want to block this image?'),
                                   message=_('All posts that use this image will be deleted and future posts of the image will be rejected.'),
                                   form=form)

    return redirect(referrer())


@bp.route('/post/<int:post_id>/block_image_purge_posts', methods=['GET', 'POST'])
@login_required
@permission_required('change instance settings')
def post_block_image_purge_posts(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible_unless_moderating(post)
    if request.method == 'POST':
        post_ids = request.form.getlist('post_ids')

        task_selector('delete_posts_with_blocked_images', post_ids=post_ids, user_id=current_user.id,
                      send_async=not current_app.debug)

        flash(_('%(count)s posts deleted.', count=len(post_ids)))

        # `?referrer=` arrives from the hidden field the block-image form
        # forwards; user-supplied either way. See the sibling site above.
        ref = safe_redirect_target(request.args.get('referrer'), '')
        if ref and '/post/' not in ref:
            return redirect(ref)
        else:
            return redirect(url_for('activitypub.community_profile',
                                    actor=post.community.link()))

    posts = Post.query.filter(Post.id.in_(posts_with_blocked_images()), Post.deleted == False).\
        order_by(desc(Post.posted_at)).all()
    # D2: an admin may act on a followers-only post they cannot view, but the page (its <head>'s oEmbed link names the
    # post's title) does not describe it to them
    return render_template('post/post_block_image_purge_posts.html',
                           post=post if can_view(post, current_user.id) else None, posts=posts,
                           title=_('Posts containing blocked images'),
                           referrer=request.args.get('referrer'))


@bp.route('/post/<int:post_id>/voting_activity', methods=['GET'])
@login_required
def post_view_voting_activity(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)

    if user_access('moderate all communities', current_user.get_id(), on=post) or post.community.is_moderator():

        post_title = post.title
        upvoters = (
            without_local_only_actors(db.session.query(User, PostVote), User)   # no voter hidden here (follow-up F6)
            .join(PostVote, PostVote.user_id == User.id)
            .filter(PostVote.post_id == post_id, PostVote.effect == 1.0)
            .order_by(PostVote.created_at)
        )
        downvoters = (
            without_local_only_actors(db.session.query(User, PostVote), User)
            .join(PostVote, PostVote.user_id == User.id)
            .filter(PostVote.post_id == post_id, PostVote.effect == -1.0)
            .order_by(PostVote.created_at)
        )

        # local users will be at the bottom of each list as ap_domain is empty for those.

        return render_template('post/post_voting_activity.html', title=_('Voting Activity'),
                               post_title=post_title, upvoters=upvoters, downvoters=downvoters)
    else:
        abort(403)


@bp.route('/comment/<int:comment_id>/voting_activity', methods=['GET'])
@login_required
def post_reply_view_voting_activity(comment_id: int):
    post_reply = db.session.get(PostReply, comment_id) or abort(404)
    refuse_invisible(post_reply)

    if user_access('moderate all communities', current_user.get_id(), on=post_reply) or post_reply.community.is_moderator():

        reply_text = post_reply.body
        upvoters = (
            without_local_only_actors(db.session.query(User, PostReplyVote), User)   # no voter hidden here (follow-up F6)
            .join(PostReplyVote, PostReplyVote.user_id == User.id)
            .filter(PostReplyVote.post_reply_id == comment_id, PostReplyVote.effect == 1.0)
            .order_by(PostReplyVote.created_at)
        )
        downvoters = (
            without_local_only_actors(db.session.query(User, PostReplyVote), User)
            .join(PostReplyVote, PostReplyVote.user_id == User.id)
            .filter(PostReplyVote.post_reply_id == comment_id, PostReplyVote.effect == -1.0)
            .order_by(PostReplyVote.created_at)
        )

        # local users will be at the bottom of each list as ap_domain is empty for those.

        return render_template('post/post_reply_voting_activity.html', title=_('Voting Activity'),
                               reply_text=reply_text, upvoters=upvoters, downvoters=downvoters)
    else:
        abort(403)


@bp.route('/post/<int:post_id>/fixup_from_remote', methods=['POST'])
@login_required
@permission_required('change instance settings')
def post_fixup_from_remote(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)

    # will fail for some MBIN objects for same reason that 'View original on ...' does
    # (ap_id is lowercase, but original URL was mixed-case and remote instance software is case-sensitive)
    remote_post_request = get_request(post.ap_id, headers={'Accept': AP_FETCH_ACCEPT})
    if remote_post_request.status_code == 200:
        remote_post_json = remote_post_request.json()
        remote_post_request.close()
        if 'type' in remote_post_json and remote_post_json['type'] == 'Page':
            before = (post.domain_id, post.image_id, post.url)
            post.domain_id = post.image_id = post.url = None
            db.session.commit()
            update_json = {'type': 'Update', 'object': remote_post_json}
            if update_post_from_activity(post, update_json) is False:   # refused, so the post stays as it was
                post.domain_id, post.image_id, post.url = before
                db.session.commit()
            elif before[1]:
                File.query.filter_by(id=before[1]).delete()
                db.session.commit()

    return redirect(post.slug if post.slug else url_for('activitypub.post_ap', post_id=post.id))


@bp.route('/post/<int:post_id>/cross-post', methods=['GET', 'POST'])
@login_required
def post_cross_post(post_id: int):
    post = db.session.get(Post, post_id) or abort(404)

    # D1109. The page names the post it is about, and D998 fixed the community
    # list on the same form without this end of it: a non-member reached the
    # page for a PRIVATE community's post and was handed the post itself.
    # Measured: `PROBE ao1 cross-post of a private post: 200 | post handed to
    # the template: SECRETTITLE`.
    refuse_private_community(post)
    refuse_unpublished_post(post)
    refuse_invisible(post)
    if not is_open(post):
        abort(404)      # a followers-only post is never cross-posted

    form = CrossPostForm()

    if form.validate_on_submit():
        # D1114. `search_for_community` does `address[1:].split('@')` and
        # unpacks two values, so a name typed without a server -- which is
        # what this form's own suggestions look like for a local community --
        # was `ValueError: not enough values to unpack (expected 2, got 1)`,
        # a 500 on an ordinary submission. `post_move` normalises the same
        # input one screen away; this end did not (fact 478).
        search = form.which_community.data.lower().strip()
        if '@' not in search:
            search += f'@{current_app.config["SERVER_NAME"]}'
        community = search_for_community(f'!{search}', allow_fetch=False)
        if community:
            post_type = post_type_to_form_url_type(post.type, post.url)
            response = make_response(
                redirect(url_for('community.add_post', actor=community.link(), type=post_type, source=str(post.id))))
            response.set_cookie('cross_post_community_id', str(community.id), max_age=timedelta(days=28))
            response.delete_cookie('post_title')
            response.delete_cookie('post_description')
            response.delete_cookie('post_tags')
            response.delete_cookie('post_community')
            return response
        else:
            flash(_('Could not find that community.'), 'error')
            return redirect(url_for('post.post_cross_post', post_id=post_id))
    else:
        breadcrumbs = []
        breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
        breadcrumb.text = _('Home')
        breadcrumb.url = '/'
        breadcrumbs.append(breadcrumb)
        breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
        breadcrumb.text = _('Communities')
        breadcrumb.url = '/communities'
        breadcrumbs.append(breadcrumb)

        # D1110. A cookie is whatever the caller sends: `int('banana')` is
        # `ValueError: invalid literal for int() with base 10: 'banana'`, and
        # an id that no longer resolves is `AttributeError` on
        # `.lemmy_link()`. Both were 500s on a page that has a perfectly good
        # answer without the convenience -- an empty field.
        remembered = request.cookies.get('cross_post_community_id')
        if remembered:
            try:
                last_community = db.session.get(Community, int(remembered))
            except (TypeError, ValueError):
                last_community = None
            if last_community is not None:
                form.which_community.data = last_community.lemmy_link().replace('!', '')

        return render_template('post/post_cross_post.html', title=_('Cross post'), form=form, post=post,
                               breadcrumbs=breadcrumbs)


@bp.route('/post_preview', methods=['POST'])
@login_required
def preview():
    preview_type = request.args.get('type', None)
    preview_id = request.args.get('id', None)
    preview_top = request.args.get('top', None)

    oob_target = ""
    target_id = ""
    additional_classes = ""

    if preview_top:
        oob_target = oob_target + "top_"

    if preview_type and preview_type.startswith("comment"):   # no type is no preview kind, not a 500
        oob_target = oob_target + "comment_preview_"
        if preview_top:
            target_id = "#textarea_comment_to_preview"
        elif preview_type.endswith("_edit"):
            target_id = "#textarea_reply_edit_preview_"
        else:
            target_id = "#textarea_in_reply_to_preview_"
           
        if preview_id and not preview_top:
            target_id += preview_id
    
    elif preview_type == "post" or preview_type == "wiki":
        oob_target = "post_preview_btn"
        target_id = "#preview"
    
    if preview_id:
        oob_target = oob_target + preview_id
    
    if preview_type == "comment" and not preview_top:
        additional_classes = "mt-2"
    
    preview_url = url_for('post.preview', type=preview_type, id=preview_id, top=preview_top)

    html_preview = markdown_to_html(request.form.get('body'))

    return render_template('post/_post_preview.html', preview=html_preview, oob_target=oob_target,
                           preview_url=preview_url, target_id=target_id, additional_classes=additional_classes)


@bp.route('/post/<int:post_id>/ical', methods=['GET'])
@login_required_if_private_instance
def show_post_ical(post_id: int):
    with limiter.limit('30/minute'):
        post = db.session.get(Post, post_id) or abort(404)
        if post.type != POST_TYPE_EVENT:
            abort(404)

        # D1105. This route carries no access decorator of its own and made no
        # check: a PRIVATE community's event handed its title, its description
        # and its start time to anyone who asked. Measured: `PROBE an1 ical of
        # a private event: 200 | title: True`. The `post.event` guard is the
        # other half -- `post.type` and the Event row are separate, and a post
        # that claims to be an event without one was `AttributeError` on
        # `post.event.start`.
        refuse_private_community(post)
        refuse_unpublished_post(post)
        refuse_invisible(post)
        if post.event is None:
            abort(404)

        ical = Calendar(creator='PieFed')
        evt = ics.Event(uid=post.ap_id)
        evt.name = post.title
        evt.description = f'For more information see {post.ap_id}'
        evt.begin = post.event.start
        if post.event.start and post.event.end and post.event.end > post.event.start:
            evt.end = post.event.end
        alarm = DisplayAlarm(display_text=str(escape(post.title)), trigger=timedelta(minutes=30))
        evt.alarms += [alarm]
        ical.events.add(evt)
        ical_data = ical.serialize()
        ical_data = ical_data.replace("BEGIN:VCALENDAR",
                                      f"BEGIN:VCALENDAR\nX-WR-CALNAME:{escape(post.title)}\nX-WR-TIMEZONE:UTC")
        resp = make_response(ical_data)
        resp.headers['Content-Disposition'] = 'inline; filename="' + slugify(post.title) + '.ics"'
        # cache for 1 hour; only in the reader's own cache when logged in, since that calendar can hold local-only
        # events (and private-instance ones) a shared cache would replay to the next reader of the URL
        resp.headers['Cache-Control'] = f"{'private' if current_user.is_authenticated else 'public'}, max-age=3600"
        resp.mimetype = 'text/calendar'
        return resp


def _detector_answer(response):
    """The configured AI detector's JSON answer, or None when it is not JSON."""
    try:
        return response.json()
    except ValueError:
        return None


def _ai_verdict(answer) -> dict | None:
    """One verdict from the AI detector's answer, or None when it is not the shape expected. The answer comes from a
    network service, so nothing in it is trusted: it is checked here, and the template escapes the words."""
    if not isinstance(answer, dict):
        return None
    result, confidence = answer.get('detection_result'), answer.get('confidence')
    if (not isinstance(result, str) or isinstance(confidence, bool) or not isinstance(confidence, (int, float))
            or not math.isfinite(confidence)):
        return None
    return {'result': result, 'ai': result == 'ai', 'percent': int(confidence * 100)}


@bp.route('/post/<int:post_id>/check_ai', methods=['POST'])
@login_required
def post_check_ai(post_id):
    # D1107. No decorator and no check: an anonymous caller made this
    # instance issue an outbound request to the configured detector, once per
    # call, with no rate limit of its own -- D1025's shape. Measured: `PROBE
    # an3 anonymous check_ai: 200 | outbound fetch: True`.
    # D1108. `db.session.get` answers None for an id that does not resolve,
    # and the fetch below reads `post.ap_id`: `AttributeError: 'NoneType'
    # object has no attribute 'ap_id'`.
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    refuse_private_community(post)
    if current_app.config['DETECT_AI_ENDPOINT']:
        is_ai = get_request(f"{current_app.config['DETECT_AI_ENDPOINT']}?url={post.ap_id}")
        if is_ai and is_ai.status_code == 200:
            answer = _detector_answer(is_ai)
            if isinstance(answer, dict) and answer.get('detection_result') == 'none':
                return render_template('post/_ai_check_result.html', post=post, blocked=True, verdicts=[])
            verdict = _ai_verdict(answer)
            if verdict is None:
                return ''
            verdicts = [dict(verdict, label='Post', offer_flag=verdict['ai'])]
            attachment = _ai_verdict(answer.get('attachment'))
            if attachment is not None:
                verdicts.append(dict(attachment, label='Link', offer_flag=False))
            return render_template('post/_ai_check_result.html', post=post, blocked=False, verdicts=verdicts)

        # D1113. A detector that answers anything but 200 is not a verdict,
        # and this arm had no return: the view returned None and Flask
        # answered `TypeError: The view function for 'post.post_check_ai' did
        # not return a valid response`. D1012's shape -- a 500 in the logs
        # where the button should simply have gone quiet.
        return ''
    else:
        return _('Not configured.')


@bp.route('/post/<int:post_id>/set_ai', methods=['POST'])
@login_required
def post_set_ai(post_id):
    # D1127. `db.session.get` answers None and the test below reads
    # `post.user_id`; and a caller who is not permitted was told **'Done'**
    # with nothing written -- a refusal reported as a success, which is worse
    # than either a refusal or a success.
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    if current_user.is_authenticated and (user_access('moderate all communities', current_user.get_id(), on=post) or post.user_id == current_user.id or post.community.is_moderator()):
        labels_before = post_labels(post)
        post.ai_generated = True
        db.session.commit()
        record_label_change(post, labels_before, current_user)
        return _('Done')
    else:
        abort(401)


@bp.route('/post/<int:post_id>/set_read', methods=['POST'])
@login_required
def post_set_read(post_id):
    refuse_invisible_ids(post_id=post_id)
    shared_post.mark_post_read([post_id], True, current_user.id)
    return ''


@bp.route('/post_reply/<int:post_reply_id>/check_ai', methods=['POST'])
@login_required
def post_reply_check_ai(post_reply_id):
    # D1107's twin, with D1108's miss as well: `post_reply.body` on None.
    post_reply = db.session.get(PostReply, post_reply_id) or abort(404)
    refuse_invisible(post_reply)
    refuse_private_community(post_reply.post)
    if current_app.config['DETECT_AI_ENDPOINT']:
        if len(post_reply.body or '') > 100:
            is_ai = get_request(f"{current_app.config['DETECT_AI_ENDPOINT']}?url={post_reply.ap_id}")
            if is_ai and is_ai.status_code == 200:
                # The detector's answer was put into this HTML unescaped here (the post route escaped it, D1381),
                # and an answer of any other shape was a 500.
                verdict = _ai_verdict(_detector_answer(is_ai))
                if verdict is None:
                    return ''
                return render_template('post/_ai_check_result.html', post_reply=post_reply, blocked=False, reply=True,
                                       verdicts=[dict(verdict, label=None, offer_flag=False)])

            # D1113's twin.
            return ''
        else:
            return _('Body text is too short to be sure.')
    else:
        return _('Not configured.')


@bp.route('/post_reply/<int:post_reply_id>/choose_answer', methods=['POST'])
@fragment_or_back(to_reply)   # modern UI: a plain form POST goes back to the page
@login_required
def post_reply_choose_answer(post_reply_id):
    # D1357, which is D1127's repair on the two siblings it missed. `db.session.get`
    # answers None, and an ADMIN or MODERATOR -- whose permission is the FIRST
    # disjunct, so it short-circuits past the reads that would have raised here --
    # reached `choose_answer`, where `post_reply.answer = True` was
    # `AttributeError: 'NoneType' object has no attribute 'answer'`: a 500 for a
    # reply id that does not exist. An anonymous caller never saw it, because
    # `current_user.is_authenticated` short-circuits first.
    post_reply = db.session.get(PostReply, post_reply_id) or abort(404)
    refuse_invisible(post_reply)
    choose_answer(post_reply_id, src=SRC_WEB)   # signed in: login_required refused anyone else
    return _('Done')


@bp.route('/post_reply/<int:post_reply_id>/unchoose_answer', methods=['POST'])
@fragment_or_back(to_reply)   # modern UI: a plain form POST goes back to the page
@login_required
def post_reply_unchoose_answer(post_reply_id):
    post_reply = db.session.get(PostReply, post_reply_id) or abort(404)  # D1357
    refuse_invisible(post_reply)
    unchoose_answer(post_reply_id, src=SRC_WEB)   # signed in: login_required refused anyone else
    return _('Done')


@bp.route('/post/<int:post_id>/share_mastodon', methods=['GET', 'POST'])
@login_required_if_private_instance
def post_share_mastodon(post_id):
    post = db.session.get(Post, post_id) or abort(404)
    refuse_invisible(post)
    form = ShareMastodonForm()
    if form.validate_on_submit():
        # D1121. The field is a Length check and nothing else, and its value
        # went straight into the host part of a redirect, so anything typed
        # -- or carried in on a crafted link -- became the destination.
        # Measured: `PROBE aq3 share to an arbitrary host: 302 ->
        # https://evil.example/phish?x=/share?text=MINE&url=...`. A domain is
        # a hostname: no scheme, no path, no credentials, no port.
        domain = form.domain.data.strip().lower()
        if not re.fullmatch(r'[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+',
                            domain):
            flash(_('That is not a domain name.'), 'error')
            return redirect(url_for('post.post_share_mastodon', post_id=post.id))

        # The same measurement showed the OTHER end of the URL: `post.slug` is
        # None until the post has one, and an f-string writes that out as the
        # four characters "None".
        post_url = post.slug if post.slug else url_for('activitypub.post_ap',
                                                       post_id=post.id)
        # encoded: a title with & or # in it would otherwise end the text early or start the fragment
        query = urlencode({'text': post.title, 'url': f"https://{current_app.config['SERVER_NAME']}{post_url}"})
        resp = make_response(redirect(f"https://{domain}/share?{query}"))
        resp.set_cookie('mastodon_share', domain, expires=datetime(year=2099, month=12, day=30),
                        httponly=True, samesite='Lax')
        return resp

    form.domain.data = request.cookies.get('mastodon_share', 'mastodon.social')
    return render_template('generic_form.html', form=form, title=_('Share on Mastodon'))


MAX_MEASURED_DIMENSION = 100_000   # pixels; past any real image or video


@bp.route('/post_image/<int:fid>/set_dimensions', methods=['POST'])
@login_required
def post_image_set_dimensions(fid):
    # A teaser's image or video measured in the reader's browser (scripts.js setupGetDimensions). Only a dimension the
    # file lacks is set, so a reader cannot change one already known; a missing, non-numeric or absurd value is a 400,
    # not a 500 from int(None)
    file = db.session.get(File, fid) or abort(404)
    width = request.form.get('width', type=int)
    height = request.form.get('height', type=int)
    if not all(value is not None and 0 < value <= MAX_MEASURED_DIMENSION for value in (width, height)):
        abort(400)
    if not file.width:
        file.width = width
    if not file.height:
        file.height = height
    db.session.commit()
    return ''
