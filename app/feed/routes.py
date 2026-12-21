# ----- imports -----
from collections import namedtuple
from datetime import timezone
from random import randint
from typing import List

from flask import g, current_app, request, redirect, url_for, flash, abort, make_response
from markupsafe import Markup, escape
from flask_babel import _
from flask_login import current_user
from flask_wtf.csrf import generate_csrf
from slugify import slugify
from sqlalchemy import desc, or_

from app.extensions import db, cache, celery
from app.branding import current_branding
from app.activitypub.signature import RsaKeys, send_post_request
from app.activitypub.objects import extract_domain_and_actor
from app.community.util import save_icon_file, save_banner_file, hashtags_used_in_communities
from app.constants import SUBSCRIPTION_OWNER, SUBSCRIPTION_MODERATOR, POST_TYPE_IMAGE, \
    POST_TYPE_LINK, POST_TYPE_VIDEO, NOTIF_FEED, SUBSCRIPTION_MEMBER, SUBSCRIPTION_NONMEMBER, SRC_WEB
from app.federation_urls import activity_id, domain_site_name
from app.feed import bp
from app.feed.forms import AddCopyFeedForm, EditFeedForm, SearchRemoteFeed
from app.feed.util import feeds_for_form, refuse_bad_parent, search_for_feed, actor_to_feed, feed_communities_for_edit, \
    feed_to_leave
from app.feed_domains import community_shown_here, feed_may_join, feeds_shown_here_clause, shown_feed_communities
from app.inoculation import inoculation
from app.models import Feed, FeedMember, FeedItem, Community, NotificationSubscription, \
    CommunityMember, User, FeedJoinRequest, Instance, Topic, CommunityJoinRequest
# The module, not the names: app.shared.community reaches this file through a blueprint
# package before they are defined (import cycle: app.shared.community)
import app.shared.community as shared_community
# The module, not the names: app.shared.feed reaches this file through a blueprint
# package before they are defined (import cycle: app.shared.feed)
import app.shared.feed as shared_feed
from app.local_names import actor_handle, local_named
from app.storefront import current_storefront, domain_for_host, path_name, storefront_link, storefront_url
from app.shared.upload import is_refused_upload
from app.local_only import found_here, local_only_visible_rss
from app.utils import site_last_active, back, show_ban_message, piefed_markdown_to_lemmy_markdown, markdown_to_html, render_template, \
    user_filters_posts, joined_communities, menu_instance_feeds, validation_required, feed_membership, \
    gibberish, get_task_session, instance_banned, menu_subscribed_feeds, referrer, community_membership, \
    paginate_post_ids, get_deduped_post_ids, get_request, post_ids_to_models, recently_upvoted_posts, \
    recently_downvoted_posts, joined_or_modding_communities, login_required_if_private_instance, \
    communities_banned_from, reported_posts, user_notes, login_required, moderating_communities_ids, approval_required, \
    blocked_or_banned_instances, blocked_communities, block_honey_pot, user_pronouns, \
    community_membership_private, check_anoobis, calculate_rss_cache_timeout, feed_readable_by, refuse_if_private_instance, feed_entry_body, as_rss_reader
from app.utils import ap_alternate_url, quoted_etag
from app.rss_extras import RSSFeed
import app.community.routes as community_routes
from app.form_choices import select_choices


from app.permissions import user_access
@bp.route('/feed/new', methods=['GET', 'POST'])
@login_required
def feed_new():
    if current_user.banned:
        return show_ban_message()

    form = AddCopyFeedForm()
    if g.site.enable_nsfw is False:
        form.nsfw.render_kw = {'disabled': True}
    if g.site.enable_nsfl is False:
        form.nsfl.render_kw = {'disabled': True}
    if not user_access('manage instance feeds', current_user.get_id()):
        form.is_instance_feed.render_kw = {'disabled': True}
    form.parent_feed_id.choices = select_choices(feeds_for_form(0, current_user.id, current_user.home_domain()))

    if form.validate_on_submit():
        form.url.data = slugify(form.url.data.strip().split('/')[0], separator='_').lower()
        if not form.public.data:
            form.url.data = slugify(form.url.data.strip(), separator='_').lower() + '/' + current_user.user_name.lower()

        # The disabled widgets at :46-49 are a browser-side hint and constrain
        # nothing, so the site's own switches are enforced here, where g.site is
        # already being read. make_feed writes both flags unconditionally --
        # unlike edit_feed, which guards them -- and it is floored and closed, so
        # the check lives in the route. The API create path has the same hole and
        # is registered rather than repaired here (R1).
        if g.site.enable_nsfw is False:
            form.nsfw.data = False
        if g.site.enable_nsfl is False:
            form.nsfl.data = False

        try:
            shared_feed.make_feed(form, SRC_WEB, None, form.icon_file.data, form.banner_file.data)
        except Exception as e:
            # An icon or banner process_upload will not store was a 500; it is the form again, as filled in.
            if not is_refused_upload(e):
                raise
            flash(_('The icon or banner is not an image of a type this site accepts.'), 'error')
        else:
            flash(_('Your new Feed has been created.'))
            return redirect(url_for('user.user_myfeeds', actor=current_user.link()))

    refuse_bad_parent(form)

    # Create Feed from a topic
    # D1395. `type=int`, and read ONCE rather than twice. A 404 rather than an
    # AttributeError: the id comes from a query string, and the link carrying it
    # may have been opened before the topic was deleted. The rest of this file
    # uses get_or_404 for the same reason. Without the conversion
    # `?topic_id=abc` was `InvalidTextRepresentation` out of `db.session.get`
    # -- a 500 for the id that is not one, where the id that names nothing
    # already had its 404.
    if topic_id := request.args.get('topic_id', type=int):
        topic = db.session.get(Topic, topic_id) or abort(404)
        community_apids = []
        for community in topic.communities:
            community_apids.append(community.lemmy_link().replace('!', ''))
        form.title.data = topic.name
        form.url.data = topic.machine_name
        form.communities.data = '\n'.join(community_apids)

    return render_template('feed/feed_new.html', title=_('Create a Feed'), form=form,
                           current_app=current_app, )


@bp.route('/feed/add_remote', methods=['GET', 'POST'])
@login_required
def feed_add_remote():
    if current_user.banned:
        return show_ban_message()
    form = SearchRemoteFeed()
    new_feed = None
    lookup_failed = False
    if form.validate_on_submit():
        address = form.address.data.strip().lower()

        if address.startswith('~') and '@' in address:
            try:
                new_feed = search_for_feed(address, signed_in=current_user.is_authenticated)
            except Exception as e:
                # D720: a blocked instance and an unreachable one each get their own message, not also 'not found'
                lookup_failed = True
                if 'is blocked.' in str(e):
                    flash(_('Sorry, that instance is blocked, check https://gui.fediseer.com/ for reasons.'), 'warning')
                else:
                    current_app.logger.warning(f'Remote lookup of {address} failed: {e}')
                    flash(_("Couldn't reach that server, try again later."), 'warning')
        elif address.startswith('@') and '@' in address[1:]:
            # todo: the user is searching for a person instead
            ...
        elif '@' in address:
            new_feed = search_for_feed('~' + address, signed_in=current_user.is_authenticated)
        elif address.startswith('https://') or address.startswith('http://'):
            server, feed = extract_domain_and_actor(address)
            new_feed = search_for_feed('~' + feed + '@' + server, signed_in=current_user.is_authenticated)
        else:
            message = Markup(
                _('Accepted address formats: ~feedname@server.name or https://server.name/f/feedname.'))
            flash(message, 'error')
        if new_feed is None and not lookup_failed:
            if g.site.enable_nsfw:
                flash(_('Feed not found.'), 'warning')
            else:
                flash(_('Feed not found. If you are searching for a nsfw feed it is blocked by this instance.'),
                      'warning')
        elif new_feed is not None:
            cache.delete_memoized(feed_membership, current_user, new_feed)

    return render_template('feed/add_remote.html',
                           title=_('Add remote feed'), form=form, new_feed=new_feed,
                           subscribed=feed_membership(current_user, new_feed) >= SUBSCRIPTION_MEMBER,
                           )


@bp.route('/feed/<int:feed_id>/edit', methods=['GET', 'POST'])
@login_required
def feed_edit(feed_id: int):
    if current_user.banned:
        return show_ban_message()
    # load the feed
    feed_to_edit: Feed = db.session.get(Feed, feed_id) or abort(404)
    if not shared_feed.may_edit_feed(feed_to_edit, current_user.id):
        abort(404)
    edit_feed_form = EditFeedForm()
    edit_feed_form.parent_feed_id.choices = select_choices(feeds_for_form(feed_id, feed_to_edit.user_id, feed_to_edit.home_domain()))
    edit_feed_form.feed_id = feed_id
    edit_feed_form.feed_domain = feed_to_edit.home_domain()   # a rename keeps the feed's home domain, and is checked there
    edit_feed_form.owner_user_name = db.session.get(User, feed_to_edit.user_id).user_name

    if not user_access('manage instance feeds', current_user.get_id()):
        edit_feed_form.is_instance_feed.render_kw = {'disabled': True}

    if feed_to_edit.subscriptions_count > 1:
        edit_feed_form.url.render_kw = {'disabled': True}

    if edit_feed_form.validate_on_submit():
        # D711: the slug is edit_feed's alone. Renaming here first hid the rename
        # from it, so a renamed feed's ActivityPub urls were never moved.
        old_url = feed_to_edit.name
        try:
            shared_feed.edit_feed(edit_feed_form, feed_to_edit, SRC_WEB, None, edit_feed_form.icon_file.data, edit_feed_form.banner_file.data, from_scratch=False)
        except Exception as e:
            # As feed_new: refused before edit_feed changes anything.
            if not is_refused_upload(e):
                raise
            flash(_('The icon or banner is not an image of a type this site accepts.'), 'error')
            return redirect(url_for('feed.feed_edit', feed_id=feed_id))
        url_changed = feed_to_edit.name != old_url

        flash(_('Settings saved.'))
        if url_changed:
            if referrer().endswith(old_url):
                return redirect('/f/' + feed_to_edit.link())
            else:
                return redirect(referrer())
        else:
            return redirect(referrer())

    refuse_bad_parent(edit_feed_form)

    # add the current data to the form
    edit_feed_form.title.data = feed_to_edit.title
    edit_feed_form.url.data = feed_to_edit.name
    edit_feed_form.description.data = feed_to_edit.description
    edit_feed_form.communities.data = feed_communities_for_edit(feed_to_edit.id)
    edit_feed_form.show_child_posts.data = feed_to_edit.show_posts_in_children
    edit_feed_form.parent_feed_id.data = feed_to_edit.parent_feed_id
    if g.site.enable_nsfw is False:
        edit_feed_form.nsfw.render_kw = {'disabled': True}
    else:
        edit_feed_form.nsfw.data = feed_to_edit.nsfw
    if g.site.enable_nsfl is False:
        edit_feed_form.nsfl.render_kw = {'disabled': True}
    else:
        # nsfl, from the nsfl column. This read the nsfw column into nsfw.data,
        # so the NSFL box rendered unchecked whatever the feed said -- and since
        # the form round-trips, saving any edit to an NSFL feed cleared the flag.
        edit_feed_form.nsfl.data = feed_to_edit.nsfl
    edit_feed_form.public.data = feed_to_edit.public
    edit_feed_form.is_instance_feed.data = feed_to_edit.is_instance_feed

    return render_template('feed/feed_edit.html', form=edit_feed_form, )


@bp.route('/feed/<int:feed_id>/delete', methods=['POST'])
@login_required
def feed_delete(feed_id: int):

    feed = db.session.get(Feed, feed_id) or abort(404)

    shared_feed.delete_feed(feed_id, SRC_WEB)

    flash(_('Feed deleted'))

    # clear instance feeds for dropdown menu cache
    if feed.is_instance_feed:
        cache.delete_memoized(menu_instance_feeds)

    # send the user back to the page they came from or main
    return back(url_for('main.index'))


@bp.route('/feed/<int:feed_id>/copy', methods=['GET', 'POST'])
@login_required
def feed_copy(feed_id: int):
    if current_user.banned:
        return show_ban_message()
    # load the feed
    feed_to_copy = db.session.get(Feed, feed_id) or abort(404)
    # D1394. Copying is a read: the new feed is built from this one's title,
    # description and every FeedItem in it. Only the id was needed, so any
    # logged-in account could take a copy of a private feed it cannot open and
    # then read the copy, which is its own.
    # nor is a feed this storefront hides (an onion feed, off the onion) one to copy: the answer for a missing feed
    if not feed_readable_by(feed_to_copy, current_user.id if current_user.is_authenticated else None):
        abort(404)
    copy_feed_form = AddCopyFeedForm()
    copy_feed_form.parent_feed_id.choices = select_choices(feeds_for_form(0, current_user.id, current_user.home_domain()))

    if not user_access('manage instance feeds', current_user.get_id()):
        copy_feed_form.is_instance_feed.render_kw = {'disabled': True}

    if copy_feed_form.validate_on_submit():
        # split('/')[0] first, as feed_new:57 does. apply_feed_url_rules has
        # already rewritten a private feed's url to '<slug>/<owner>' during form
        # validation, so slugifying the whole string turned the '/' into '_' and
        # the append below added the owner a second time:
        # 'privatecopy' -> 'privatecopy_feedowner/feedowner'.
        copy_feed_form.url.data = slugify(copy_feed_form.url.data.strip().split('/')[0],
                                          separator='_').lower()
        if not copy_feed_form.public.data:
            copy_feed_form.url.data = copy_feed_form.url.data + '/' + current_user.user_name.lower()
        # feed_copy builds its Feed inline, so it reaches neither make_feed's
        # admin check (D675) nor feed_new's site-switch check (D702). Both are
        # enforced here, on the same terms: only an admin may publish an
        # instance feed, and the site's own NSFW/NSFL switches win over whatever
        # the form carries, since the disabled widgets are a browser-side hint.
        if not user_access('manage instance feeds', current_user.get_id()):
            copy_feed_form.is_instance_feed.data = False
        if g.site.enable_nsfw is False:
            copy_feed_form.nsfw.data = False
        if g.site.enable_nsfl is False:
            copy_feed_form.nsfl.data = False
        # the copy is made on the copier's home domain, as feed_new's feed is
        home = current_user.home_domain()
        # a feed name is unique on its domain: refuse a taken one here, not as an IntegrityError at commit (D681)
        if db.session.query(Feed).filter(local_named(Feed, copy_feed_form.url.data, home)).first() is not None:
            flash(_('A Feed with this url already exists.'), 'error')
            return redirect(url_for('feed.feed_copy', feed_id=feed_id))
        try:
            parent_feed_id = shared_feed.parent_feed_on(home, copy_feed_form.parent_feed_id.data)
        except ValueError:
            abort(400)
        private_key, public_key = RsaKeys.generate_keypair()
        feed = Feed(user_id=current_user.id, title=copy_feed_form.title.data, name=copy_feed_form.url.data,
                    machine_name=copy_feed_form.url.data,
                    description=piefed_markdown_to_lemmy_markdown(copy_feed_form.description.data),
                    description_html=markdown_to_html(copy_feed_form.description.data),
                    show_posts_in_children=copy_feed_form.show_child_posts.data,
                    nsfw=copy_feed_form.nsfw.data, nsfl=copy_feed_form.nsfl.data,
                    private_key=private_key,
                    public_key=public_key,
                    public=copy_feed_form.public.data, is_instance_feed=copy_feed_form.is_instance_feed.data,
                    **shared_feed.feed_identity(home, copy_feed_form.url.data),
                    subscriptions_count=1)
        feed.parent_feed_id = parent_feed_id
        icon_file = request.files.get('icon_file')
        if icon_file and icon_file.filename != '':
            file = save_icon_file(icon_file, directory='feeds')
            if file:
                feed.icon = file
        banner_file = request.files.get('banner_file')
        if banner_file and banner_file.filename != '':
            # A banner save_banner_file refuses is its 400, and the copy is never made: the icon already stored
            # for it, every size and locally or in S3, is deleted again, as nothing will ever refer to it.
            try:
                file = save_banner_file(banner_file, directory='feeds')
            except Exception:
                if feed.icon:
                    feed.icon.delete_from_disk(purge_cdn=False)
                raise
            if file:
                feed.image = file
        db.session.add(feed)
        db.session.commit()

        # get the FeedItems from the feed being copied and
        # make sure they all come over to the new Feed
        # (a community hidden from the copier here is not copied: their feed would hold one they cannot see)
        old_feed_items = [item for item in FeedItem.query.filter_by(feed_id=feed_to_copy.id)
                          if community_shown_here(db.session.get(Community, item.community_id), True)]
        for item in old_feed_items:
            fi = FeedItem(feed_id=feed.id, community_id=item.community_id)
            db.session.add(fi)
            db.session.commit()

        # also subscribe the user to any community they are not already subscribed to
        member_of_ids = []
        member_of = CommunityMember.query.filter_by(user_id=current_user.id).all()
        for cm in member_of:
            member_of_ids.append(cm.community_id)
        for item in old_feed_items:
            community = db.session.get(Community, item.community_id)
            if item.community_id not in member_of_ids and current_user.feed_auto_follow \
                    and feed_may_join(community, current_user):
                actor = actor_handle(community)   # its own domain: a worker has no storefront
                if current_app.debug:  # D719: dispatch, as join_feed does
                    community_routes.do_subscribe(actor, current_user.id, joined_via_feed=True)
                else:
                    community_routes.do_subscribe.delay(actor, current_user.id, joined_via_feed=True)

        feed.num_communities = len(old_feed_items)
        db.session.add(feed)
        db.session.commit()

        membership = FeedMember(user_id=current_user.id, feed_id=feed.id, is_owner=True)
        db.session.add(membership)
        db.session.commit()

        flash(_('Your new Feed has been created.'))
        return redirect(url_for('user.user_myfeeds', actor=current_user.link()))  # D721: as feed_new does

    refuse_bad_parent(copy_feed_form)

        # add the current data to the form
    copy_feed_form.title.data = feed_to_copy.title
    copy_feed_form.url.data = feed_to_copy.name
    copy_feed_form.description.data = feed_to_copy.description
    copy_feed_form.communities.data = feed_communities_for_edit(feed_to_copy.id)
    copy_feed_form.show_child_posts.data = feed_to_copy.show_posts_in_children
    if g.site.enable_nsfw is False:
        copy_feed_form.nsfw.render_kw = {'disabled': True}
    else:
        copy_feed_form.nsfw.data = feed_to_copy.nsfw
    if g.site.enable_nsfl is False:
        copy_feed_form.nsfl.render_kw = {'disabled': True}
    else:
        # nsfl, from the nsfl column -- D701's twin, which read the nsfw column
        # into nsfw.data and left the NSFL box unchecked whatever the feed said.
        copy_feed_form.nsfl.data = feed_to_copy.nsfl
    copy_feed_form.public.data = feed_to_copy.public
    copy_feed_form.is_instance_feed.data = feed_to_copy.is_instance_feed

    return render_template('feed/feed_copy.html', form=copy_feed_form)


@bp.route('/feed/<int:feed_id>/notification', methods=['POST'])  # POST only: CSRF (D709)
@login_required
def feed_notification(feed_id: int):
    # Toggle whether the current user is subscribed to notifications about this feed's posts or not
    feed = db.session.get(Feed, feed_id) or abort(404)
    existing_notification = NotificationSubscription.query.filter(NotificationSubscription.entity_id == feed.id,
                                                                  NotificationSubscription.user_id == current_user.id,
                                                                  NotificationSubscription.type == NOTIF_FEED).first()
    if existing_notification:
        # Removing one is always allowed, even when the feed has gone private or the user was banned since: its holder
        # already knows the feed exists, so this tells nothing (task 7, review m3)
        db.session.delete(existing_notification)
        db.session.commit()
    elif not feed_readable_by(feed, current_user.id):
        abort(404)   # as for a feed nobody holds, and no subscription (task 7, review I3)
    else:  # no subscription yet, so make one
        new_notification = NotificationSubscription(name=feed.name, user_id=current_user.id, entity_id=feed.id,
                                                    type=NOTIF_FEED)
        db.session.add(new_notification)
        db.session.commit()

    return render_template('feed/_notification_toggle.html', feed=feed)


@bp.route('/feed/add_community', methods=['POST'])
@login_required
def feed_add_community():
    # this expects a user_id, a new_feed_id, a current_feed_id,
    # and a community_id
    # it will get those and then add a community to
    # a feed using the FeedItem model
    user_id = current_user.id
    # D1313. These read `int(request.args.get('new_feed_id'))`, so a request
    # that leaves the parameter out was `TypeError: int() argument must be a
    # string, a bytes-like object or a real number, not 'NoneType'` and one
    # carrying a word was a ValueError -- a 500 either way, where the checks
    # below already say what the answer should be.
    feed_id = request.form.get('new_feed_id', 0, type=int)
    current_feed_id = request.form.get('current_feed_id', 0, type=int)
    community_id = request.form.get('community_id', 0, type=int)

    # make sure the signed-in user owns the feed being added to, and -- when a
    # community is being moved out of another feed -- the feed it is moving from
    #
    # D1314. `db.session.get(...).user_id` on an id nobody has is
    # `AttributeError: 'NoneType' object has no attribute 'user_id'`, a 500
    # where the very next line says 404.
    feed = db.session.get(Feed, feed_id)
    if feed is None or feed.user_id != user_id:
        abort(404)
    if current_feed_id != 0:
        current_feed = db.session.get(Feed, current_feed_id)
        if current_feed is None or current_feed.user_id != user_id:
            abort(404)
    # D1315. Without this the FeedItem below named a community that does not
    # exist, and the insert was a ForeignKeyViolation -- the post-level twin of
    # D1125, and a 500 rather than the 404 this route gives for everything else
    # it cannot resolve.
    if found_here(Community, community_id) is None:   # hidden here or nobody's: one answer (follow-up F6)
        abort(404)

    shared_feed._feed_add_community(community_id, current_feed_id, feed_id, user_id)

    # send the user back to the page they came from or main
    return back(url_for('main.index'))


@bp.route('/feed/list', methods=['GET'])
@login_required
def feed_list():
    # this takes a user id, community id, and current_feed id,
    # and returns a set of html entries of the users feeds

    # The acting user comes from the SESSION, not the query string. This used to
    # filter on `int(request.args.get('user_id'))`, so any logged-in account
    # could read any other account's feed titles -- including feeds that account
    # had made private, since the query has no `public` filter.
    user_id = current_user.id
    # Defaults, as show_feed:459 reads its own arguments: three unguarded int()
    # calls made a request without them a 500 rather than an empty dropdown.
    community_id = request.args.get('community_id', 0, type=int)
    current_feed_id = request.args.get('current_feed_id', 0, type=int)
    # get the user's feeds
    user_feeds = Feed.query.filter_by(user_id=user_id).filter(feeds_shown_here_clause()).all()   # task 7

    # setup html base to send back
    options_html = ""

    # for loop to add the rest of the options to the html. Adding changes state, so
    # each option is a POST form carrying the CSRF token rather than a link (D664).
    csrf_token = generate_csrf()
    for feed in user_feeds:
        # skip the current_feed if it has one
        if feed.id == current_feed_id:
            continue
        # escape(): this is hand-built HTML and the title is user-supplied, so
        # the one interpolated value that is not an integer is escaped here.
        options_html = options_html + (f'<li><form method="post" action="/feed/add_community">'
                                       f'<input type="hidden" name="csrf_token" value="{csrf_token}">'
                                       f'<input type="hidden" name="new_feed_id" value="{feed.id}">'
                                       f'<input type="hidden" name="current_feed_id" value="{current_feed_id}">'
                                       f'<input type="hidden" name="community_id" value="{community_id}">'
                                       f'<button type="submit" class="dropdown-item">{escape(feed.title)}</button></form></li>')

    return options_html


# @bp.route('/f/<actor>', methods=['GET']) - defined in activitypub/routes.py, which calls this function for user requests. A bit weird.
@login_required_if_private_instance
@check_anoobis
def show_feed(feed):
    block_honey_pot()
    # if the feed is private abort, unless the logged in user is the owner of the feed
    #
    # D1394. This was the one gate of its kind; `feed_readable_by` is now the rule
    # that all eleven readers of a caller-supplied feed id share, so no reader of
    # one can be more permissive than this page again. The two empty arms it
    # replaces tested `feed.subscribed(...)` for truth rather than for
    # membership, and that call answers -1 for an unapproved join request and -2
    # for a member the owner banned: asking to join a private feed was enough to
    # read it, and being thrown out of one did not stop you.
    # A feed this reader may not read answers as one nobody holds, not with a redirect a missing one does not get
    # (task 7: the oracle parked in task 4's review).
    if not feed_readable_by(feed, current_user.id if current_user.is_authenticated else None):
        abort(404)
    
    if current_user.is_anonymous:
        if current_app.config['CONTENT_WARNING']:
            if feed.nsfl:
                flash(_("This feed is only visible to logged in users."))
                next_url = "/f/" + feed.link()
                return redirect(url_for("auth.login", next=next_url))
        else:
            if feed.nsfw or feed.nsfl:
                flash(_("This feed is only visible to logged in users."))
                next_url = "/f/" + feed.link()
                return redirect(url_for("auth.login", next=next_url))

    page = request.args.get('page', 0, type=int)
    sort = request.args.get('sort', '' if current_user.is_anonymous else current_user.default_sort)
    if sort == 'scaled':
        sort = ''
    result_id = request.args.get('result_id', gibberish(15)) if current_user.is_authenticated else None
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'
    tag = request.args.get('tag', '')
    page_length = 20 if low_bandwidth else current_app.config['PAGE_LENGTH']
    if current_user.is_authenticated and current_user.page_length and current_user.page_length < page_length:
        page_length = current_user.page_length
    post_layout = request.args.get('layout', 'list' if not low_bandwidth else None)
    if post_layout == 'masonry':
        page_length = 200
    elif post_layout == 'masonry_wide':
        page_length = 300

    breadcrumbs = []
    existing_url = '/f'

    parent_id = feed.parent_feed_id
    parents = []
    while parent_id:
        parent_feed = db.session.get(Feed, parent_id)
        parents.append(parent_feed)
        parent_id = parent_feed.parent_feed_id

    for parent_feed in reversed(parents):
        breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
        breadcrumb.text = parent_feed.title
        breadcrumb.url = f'{existing_url}/{parent_feed.link()}'
        breadcrumbs.append(breadcrumb)

    breadcrumb = namedtuple("Breadcrumb", ['text', 'url'])
    breadcrumb.text = feed.title
    breadcrumb.url = ""
    breadcrumbs.append(breadcrumb)

    current_feed = feed

    if current_feed:
        # get the feed_ids
        if current_feed.show_posts_in_children:  # include posts from child feeds
            feed_ids = get_all_child_feed_ids(current_feed)
        else:
            feed_ids = [current_feed.id]

        # for each feed get the community ids (FeedItem) in the feed
        # used for the posts searching
        feed_community_ids = []
        for fid in feed_ids:
            feed_items = FeedItem.query.filter_by(feed_id=fid).\
                join(Community, Community.id == FeedItem.community_id).\
                filter(or_(Community.private == False, Community.id.in_(community_membership_private(current_user.get_id()))))
            for item in shown_feed_communities(feed_items):   # a community hidden here takes its posts with it
                feed_community_ids.append(item.community_id)

        post_ids = get_deduped_post_ids(result_id, feed_community_ids, sort, tag)
        has_next_page = len(post_ids) > (page + 1) * page_length
        post_ids = paginate_post_ids(post_ids, page, page_length=page_length)
        posts = post_ids_to_models(post_ids, sort)

        feed_communities = Community.query.filter(
            Community.id.in_(feed_community_ids), Community.banned == False, Community.total_subscriptions_count > 0).\
            filter(Community.instance_id.not_in(blocked_or_banned_instances(current_user.get_id()))).\
            filter(Community.id.not_in(blocked_communities(current_user.get_id()))). \
            filter(or_(Community.private == False, Community.id.in_(community_membership_private(current_user.get_id())))). \
            order_by(desc(Community.total_subscriptions_count))
        feed_communities = shown_feed_communities(feed_communities)

        next_url = url_for('activitypub.feed_profile', actor=feed.link(),
                           page=page + 1, sort=sort, layout=post_layout, result_id=result_id) if has_next_page else None
        prev_url = url_for('activitypub.feed_profile', actor=feed.link(),
                           page=page - 1, sort=sort, layout=post_layout,
                           result_id=result_id if page > 1 else None) if page > 0 else None

        sub_feeds = Feed.query.filter_by(parent_feed_id=current_feed.id).order_by(Feed.name).all()

        owner = db.session.get(User, feed.user_id)

        # Voting history
        if current_user.is_authenticated:
            recently_upvoted = recently_upvoted_posts(current_user.id)
            recently_downvoted = recently_downvoted_posts(current_user.id)
            communities_banned_from_list = communities_banned_from(current_user.id)
            content_filters = user_filters_posts(current_user.id)
        else:
            recently_upvoted = []
            recently_downvoted = []
            communities_banned_from_list = []
            content_filters = {}

        resp = make_response(render_template('feed/show_feed.html', title=_(current_feed.name), posts=posts, feed=current_feed,
                                             sort=sort, owner=owner, ap_alternate=ap_alternate_url(current_feed),
                                             page=page, post_layout=post_layout, next_url=next_url, prev_url=prev_url,
                                             feed_communities=feed_communities, content_filters=user_filters_posts(current_user.id) if current_user.is_authenticated else {},
                                             tags=hashtags_used_in_communities(feed_community_ids, content_filters),
                                             sub_feeds=sub_feeds, feed_path=feed.path(), breadcrumbs=breadcrumbs,
                                             rss_feed=f"{storefront_url()}/f/{feed.path()}.rss",
                                             rss_feed_name=f"{current_feed.name} on {current_branding().name}",
                                             communities_banned_from_list=communities_banned_from_list,
                                             show_post_community=True,
                                             joined_communities=joined_or_modding_communities(current_user.get_id()),
                                             moderated_community_ids=moderating_communities_ids(current_user.get_id()),
                                             recently_upvoted=recently_upvoted, recently_downvoted=recently_downvoted,
                                             reported_posts=reported_posts(current_user.get_id()),
                                             user_notes=user_notes(current_user.get_id()),
                                             user_pronouns=user_pronouns(),
                                             inoculation=inoculation[
                                   randint(0, len(inoculation) - 1)] if g.site.show_inoculation_block else None,
                                             POST_TYPE_LINK=POST_TYPE_LINK, POST_TYPE_IMAGE=POST_TYPE_IMAGE,
                                             POST_TYPE_VIDEO=POST_TYPE_VIDEO,
                                             SUBSCRIPTION_OWNER=SUBSCRIPTION_OWNER, SUBSCRIPTION_MODERATOR=SUBSCRIPTION_MODERATOR,
                                             ))
        if current_user.is_anonymous:
            resp.headers.set('Cache-Control', 'public, max-age=30')
        else:
            resp.headers.set('Cache-Control', 'private, max-age=15, must-revalidate')

        return resp


def get_all_child_feed_ids(feed: Feed) -> List[int]:
    # recurse down the feed tree, gathering all the feed IDs found
    feed_ids = [feed.id]
    for child_feed in Feed.query.filter(Feed.parent_feed_id == feed.id):
        feed_ids.extend(get_all_child_feed_ids(child_feed))
    return feed_ids


@bp.route('/f/<feed_name>/submit', methods=['GET', 'POST'])
@login_required
@validation_required
@approval_required
def feed_create_post(feed_name):
    feed = actor_to_feed(feed_name)
    if not feed:
        abort(404)
    # D1394. `show_feed` refuses a private feed to anybody but its owner and its
    # members; this page, reached by name in the same way, listed the feed's
    # communities in its community dropdown to any logged-in account.
    if not feed_readable_by(feed, current_user.id if current_user.is_authenticated else None):
        abort(404)

    feed_community_ids = []
    for item in FeedItem.query.filter_by(feed_id=feed.id).all():
        feed_community_ids.append(item.community_id)

    communities = shown_feed_communities(Community.query.filter(Community.id.in_(feed_community_ids)).filter_by(
        banned=False)).order_by(Community.title).all()
    sub_feed_community_ids = []
    child_feeds = [feed.id for feed in Feed.query.filter(Feed.parent_feed_id == feed.id).all()]
    for cf_id in child_feeds:
        for item in FeedItem.query.filter_by(feed_id=cf_id).all():
            sub_feed_community_ids.append(item.community_id)

    sub_communities = shown_feed_communities(Community.query.filter_by(banned=False).filter(
        Community.id.in_(sub_feed_community_ids))).order_by(Community.title).all()
    # D1389. `int(request.form.get('community_id'))` behind a `!= ''` test, which
    # only rules out absent and empty -- a form field is whatever the caller sends.
    # Measured: `'abc'`, `'1.5'` and `'null'` were
    # `ValueError: invalid literal for int() with base 10` and a 500, while
    # `'999999'` and `'0'` already answered 404 through the `or abort(404)` beside
    # it. An id that does not parse names no community either, so it gets the same
    # 404 rather than a traceback.
    #
    # The two sibling sites both carry this guard already, each with a comment
    # naming the same failure: app/post/routes.py:750 (D1093's shape on a poll
    # vote) and :1062 (D1093 itself, on a reply's language). This was the third.
    posted_community_id = request.form.get('community_id', '')
    if posted_community_id != '':
        if not posted_community_id.strip().isdigit():
            abort(404)
        # one hidden here is as one nobody holds, and its name never reaches the Location (follow-up F6)
        community = found_here(Community, posted_community_id) or abort(404)
        # 307 keeps the POST and its CSRF token: join_then_add is POST-only (D994)
        return redirect(url_for('community.join_then_add', actor=community.link()), code=307)
    return render_template('feed/feed_create_post.html', communities=communities, sub_communities=sub_communities,
                           feed=feed,
                           SUBSCRIPTION_OWNER=SUBSCRIPTION_OWNER, SUBSCRIPTION_MODERATOR=SUBSCRIPTION_MODERATOR)


@bp.route('/feed/<actor>/subscribe', methods=['POST'])
@login_required
@validation_required
@approval_required
def subscribe(actor):
    # POST only, so login_required checks the CSRF token; it changed state on a GET
    shared_feed.join_feed(actor, current_user.id)
    # send them back where they came from
    return back('/f/' + actor)


@bp.route('/feed/<actor>/unsubscribe', methods=['POST'])
@login_required
def feed_unsubscribe(actor):
    # POST only, so login_required checks the CSRF token; it changed state on a GET
    feed = feed_to_leave(actor)

    if feed is not None:
        subscription = feed_membership(current_user, feed)
        if subscription:
            if subscription != SUBSCRIPTION_OWNER:
                proceed = True
                # Undo the Follow
                if not feed.is_local():  # this is a remote feed, so activitypub is needed
                    if not feed.instance.gone_forever:
                        follow_id = activity_id('follow', current_user)
                        # D89 (owner ruling): the original Follow's id, for every peer rather than only ovo.st
                        join_request = FeedJoinRequest.query.filter_by(user_id=current_user.id,
                                                                       feed_id=feed.id).first()
                        if join_request:
                            follow_id = activity_id('follow', current_user, join_request.uuid)
                        undo_id = activity_id('undo', current_user)
                        follow = {
                            "actor": current_user.public_url(),
                            "to": [feed.public_url()],
                            "object": feed.public_url(),
                            "type": "Follow",
                            "id": follow_id
                        }
                        undo = {
                            'actor': current_user.public_url(),
                            'to': [feed.public_url()],
                            'type': 'Undo',
                            'id': undo_id,
                            'object': follow
                        }
                        send_post_request(feed.ap_inbox_url, undo, current_user.private_key,
                                          current_user.public_url() + '#main-key', timeout=10)

                if proceed:
                    db.session.query(FeedMember).filter_by(user_id=current_user.id, feed_id=feed.id).delete()
                    db.session.query(FeedJoinRequest).filter_by(user_id=current_user.id, feed_id=feed.id).delete()
                    if feed.subscriptions_count:  # D710: floor and NULL guard
                        feed.subscriptions_count -= 1
                    db.session.commit()

                    # Remove the account from each community in the feed
                    if current_user.feed_auto_leave:
                        for feed_item in FeedItem.query.filter_by(feed_id=feed.id).all():
                            membership = CommunityMember.query.filter_by(user_id=current_user.id,
                                                                         community_id=feed_item.community_id).first()
                            if membership and membership.joined_via_feed:
                                # Through leave_community, not a hand-rolled
                                # delete: the shared function dispatches the
                                # Undo Follow and does the counter work, and
                                # deleting the row here left the remote
                                # community believing the user still followed it
                                # with its subscriber count one too high. Same
                                # guard as leave_feed's, per D673.
                                shared_community.leave_community(community_id=feed_item.community_id, src=SRC_WEB,
                                                bulk_leave=True)
                            db.session.query(CommunityJoinRequest).filter_by(user_id=current_user.id,
                                                                             community_id=feed_item.community_id).delete()
                            cache.delete_memoized(community_membership, current_user,
                                                  db.session.get(Community, feed_item.community_id))
                        db.session.commit()

                    flash(_('You have left %(feed_title)s', feed_title=feed.title))
                cache.delete_memoized(feed_membership, current_user, feed)
                cache.delete_memoized(menu_subscribed_feeds, current_user.id)
                cache.delete_memoized(joined_communities, current_user.id)
            else:
                # todo: community deletion
                flash(_('You need to make someone else the owner before unsubscribing.'), 'warning')

        # send them back where they came from
        return back('/f/' + actor)
    else:
        abort(404)


@bp.route('/feed/lookup/<feedname>/<domain>')
def lookup(feedname, domain):
    hosted = domain_for_host(domain)
    if hosted is not None:   # one of ours: that domain's feed, named as this storefront names it
        return redirect('/f/' + path_name(feedname, hosted.id))

    feedname = feedname.lower()
    domain = domain.lower()

    exists = Feed.query.filter_by(ap_id=f'{feedname}@{domain}').first()
    if exists:
        return redirect('/f/' + feedname + '@' + domain)
    else:
        address = '~' + feedname + '@' + domain
        if current_user.is_authenticated:
            new_feed = None
            lookup_failed = False

            try:
                new_feed = search_for_feed(address, signed_in=current_user.is_authenticated)
            except Exception as e:
                # D720: a blocked instance and an unreachable one each get their own message, not also 'not found'
                lookup_failed = True
                if 'is blocked.' in str(e):
                    flash(_('Sorry, that instance is blocked, check https://gui.fediseer.com/ for reasons.'), 'warning')
                else:
                    current_app.logger.warning(f'Remote lookup of {address} failed: {e}')
                    flash(_("Couldn't reach that server, try again later."), 'warning')
            if new_feed is None and not lookup_failed:
                if g.site.enable_nsfw:
                    flash(_('Feed not found.'), 'warning')
                else:
                    flash(_('Feed not found. If you are searching for a nsfw feed it is blocked by this instance.'),
                          'warning')
            elif new_feed is not None:
                if new_feed.banned:
                    flash(_('That feed is banned from %(site)s.', site=current_branding().name), 'warning')

            return render_template('feed/lookup_remote.html',
                                   title=_('Search result for remote feed'), new_feed=new_feed,
                                   subscribed=feed_membership(current_user, new_feed) >= SUBSCRIPTION_MEMBER)
        else:
            # send them back where they came from
            flash(_('Searching for remote feeds requires login'), 'error')
            return back('/')


@bp.route('/f/<path:feed_path>.rss', methods=['GET'])
@refuse_if_private_instance
@as_rss_reader
def show_feed_rss(feed_path):
    # the last segment names the feed (a private feed's name is `slug/owner`, so the last two are tried first); the
    # first candidate this reader may read wins, so a private row never hides a public child of the same path
    feed_url_parts = feed_path.split('/')
    reader_id = current_user.id if current_user.is_authenticated else None
    candidates = ('/'.join(feed_url_parts[-2:]), feed_url_parts[-1]) if len(feed_url_parts) > 1 else (feed_url_parts[-1],)
    feed = next((found for candidate in candidates
                 if (found := actor_to_feed(candidate, local_only_visible_rss()))   # the token's reader (review M7)
                 and feed_readable_by(found, reader_id)), None)

    # D1394. The RSS twin of `show_feed`, which refuses a private feed: only a feed the reader may read is chosen
    # above, or the title, description and posts of a private feed were readable here.

    if feed:
        # Get the feed_ids
        if feed.show_posts_in_children:  # include posts from child feeds
            feed_ids = get_all_child_feed_ids(feed)
        else:
            feed_ids = [feed.id]

        # For each feed get the community ids (FeedItem) in the feed
        feed_community_ids = []
        for fid in feed_ids:
            items = FeedItem.query.filter_by(feed_id=fid).join(Community, Community.id == FeedItem.community_id)
            for item in shown_feed_communities(items, local_only_visible_rss()):
                feed_community_ids.append(item.community_id)

        post_ids = get_deduped_post_ids('', feed_community_ids, 'new', show_local_only=local_only_visible_rss(),
                                        public_only=True)
        post_ids = paginate_post_ids(post_ids, 0, page_length=50)
        posts = post_ids_to_models(post_ids, 'new').all()

        server_url = storefront_url()   # the visitor's storefront
        rss_feed = RSSFeed(title=f'{feed.title} on {domain_site_name(current_storefront(), g.site)}',
                           link=f"{server_url}/f/{feed.link()}",
                           description=' ',
                           logo=f"{server_url}/static/images/apple-touch-icon.png",
                           self_link=f"{server_url}/f/{feed.link()}.rss")

        if language := request.args.get('lang'):    # filter by language
            posts = [post for post in posts if post.language_code() == language]

        response = make_response(rss_feed.create_feed(posts, server_url))
        response.headers.set('Content-Type', 'application/rss+xml')
        response.headers.add_header('ETag', quoted_etag(f"{feed.id}_{site_last_active()}"))
        response.headers.add_header('Cache-Control', f'public, max-age={calculate_rss_cache_timeout(posts)}')
        return response
    else:
        abort(404)
