from __future__ import annotations

import re
from datetime import timedelta

import flask
from flask import abort, current_app, flash, g
from flask_babel import _, force_locale, gettext, lazy_gettext as _l
from flask_login import current_user
from slugify import slugify
from sqlalchemy import text, func, or_
from sqlalchemy.exc import IntegrityError

from app import plugins
from app.extensions import db, cache
from app.activitypub.signature import RsaKeys
from app.shared.post_images import make_image_sizes
from app.activitypub.objects import normalise_actor_string
# The module, not the name: app.chat.util reaches this file through
# app.activitypub.signature before send_message is defined (import cycle: chat.util)
import app.chat.util as chat_util
from app.community.forms import EditCommunityForm
from app.community.util import community_theme_list, save_banner_file, save_icon_file
from app.constants import *
from app.email import from_header, mail_name, send_email
from app.messaging.render import Value, overridden
from app.federation_urls import object_base
from app.local_only import community_local_only, one_here, user_local_only
from app.local_names import local_named
from app.models import Blocklist, CommunityBlock, CommunityDeletion, Feed, CommunityMember, Notification, NotificationSubscription, \
    User, Conversation, Community, Language, File, CommunityFlair, utcnow, CommunityInvitation, CommunityFavorite, \
    CommunityFlairBlock, Topic, Post, Report, Site
from app.shared.tasks import task_selector
from app.shared.upload import process_upload, refuse_non_http_images
from app.user.utils import search_for_user
from app.storefront import current_storefront, primary_storefront, delete_memoized_everywhere, domain_authority, \
    domain_base_url, federating_base, instance_id_of, link_on, storefront_url
from app.storefront_links import canonicalise_text
from app.utils import invitation_needed, authorise_api_user, blocked_communities, shorten_string, markdown_to_html, instance_banned, \
    community_membership, joined_communities, moderating_communities, is_image_url, communities_banned_from, \
    piefed_markdown_to_lemmy_markdown, community_moderators, add_to_modlog, get_recipient_language, \
    moderating_communities_ids, moderating_communities_ids_all_users, gibberish, favorite_communities, \
    render_template, can_moderate, sanitise_posting_warning, community_membership_private, user_banned_from_community, \
    get_setting
from app.user_names import is_reserved_local_name
from app.permissions import here as permission_scope, user_access
import app.api.alpha.views as alpha_views


# function can be shared between WEB and API (only API calls it for now)
# call from admin.federation not tested
def join_community(community_id: int, src, auth=None, user_id=None):
    if src == SRC_API:
        user_id = authorise_api_user(auth)
    # Refused here for every caller, before a membership row is written: the join task checks the ban too, but when it
    # runs asynchronously its refusal comes after the row
    if user_banned_from_community(user_id, community_id):
        raise Exception('You are banned from this community')
    community = db.session.get(Community, community_id)
    if community is not None and community.is_gone():   # a Group deleted on its home server takes no new members
        raise Exception('This community was deleted on its home server')
    if community is not None and invitation_needed(db.session.get(User, user_id), community):
        raise Exception('You need an invitation to join this community')

    send_async = not (current_app.debug or src == SRC_WEB)  # False if using a browser

    sync_retval = task_selector('join_community', send_async, user_id=user_id, community_id=community_id, src=src)

    if send_async or sync_retval is True:
        existing_member = db.session.query(CommunityMember).filter_by(user_id=user_id,
                                                                      community_id=community_id).first()
        if not existing_member:
            member = CommunityMember(user_id=user_id, community_id=community_id)
            db.session.add(member)
            community.count_subscriber(db.session.get(User, user_id), 1)
            db.session.commit()
        # the join task clears these too, but an asynchronous one may run before the row above, and a read between the
        # two would cache the list without this community
        cache.delete_memoized(joined_communities, user_id)
        cache.delete_memoized(community_membership_private, user_id)

    if src == SRC_API:
        return user_id
    elif src == SRC_PLD:
        return sync_retval
    else:
        return


# function can be shared between WEB and API (only API calls it for now)
def leave_community(community_id: int, src, auth=None, bulk_leave=False):
    user_id = authorise_api_user(auth) if src == SRC_API else current_user.id
    cm = db.session.query(CommunityMember).filter_by(user_id=user_id, community_id=community_id).first()
    if cm is None:
        return user_id if src == SRC_API else None
    if not cm.is_owner and not cm.is_moderator:
        task_selector('leave_community', user_id=user_id, community_id=community_id)

        removed = db.session.query(CommunityMember).filter_by(user_id=user_id, community_id=community_id).delete()
        db.session.get(Community, community_id).count_subscriber(db.session.get(User, user_id), -removed)
        db.session.query(CommunityFlairBlock).filter_by(user_id=user_id, community_id=community_id).delete()

        db.session.commit()
        cache.delete_memoized(community_membership_private, user_id)

        if src == SRC_WEB and not bulk_leave:
            flash(_('You have left the community'))
    else:
        # todo: community deletion
        if src == SRC_API:
            raise Exception('Step down as a moderator before leaving the community')
        else:
            flash(_('You need to step down as moderator before unsubscribing.'), 'warning')
            return

    if src == SRC_API:
        return user_id
    else:
        # let calling function handle redirect
        return


def block_community(community_id: int, src, auth=None):
    if src == SRC_API:
        user_id = authorise_api_user(auth)
    else:
        user_id = current_user.id

    existing = CommunityBlock.query.filter_by(user_id=user_id, community_id=community_id).first()
    if not existing:
        db.session.add(CommunityBlock(user_id=user_id, community_id=community_id))
        db.session.commit()
        cache.delete_memoized(blocked_communities, user_id)

    if src == SRC_API:
        return user_id
    else:
        return  # let calling function handle confirmation flash message and redirect


def unblock_community(community_id: int, src, auth=None):
    if src == SRC_API:
        user_id = authorise_api_user(auth)
    else:
        user_id = current_user.id

    existing_block = CommunityBlock.query.filter_by(user_id=user_id, community_id=community_id).first()
    if existing_block:
        db.session.delete(existing_block)
        db.session.commit()
        cache.delete_memoized(blocked_communities, user_id)

    if src == SRC_API:
        return user_id
    else:
        return  # let calling function handle confirmation flash message and redirect


def invite_with_chat(community_id: int, handle: str, src, auth=None):
    if src == SRC_API:
        user_id = authorise_api_user(auth)
        user = db.session.get(User, user_id)
    else:
        user = current_user

    recipient = search_for_user(handle)
    if recipient and not recipient.banned and not instance_banned(recipient.instance.domain):
        community: Community = db.session.query(Community).filter_by(id=community_id).one()
        if community.banned or not community.can_invite(user):
            return 0

        conversation = Conversation(user_id=user.id)
        conversation.members.append(recipient)
        conversation.members.append(user)
        db.session.add(conversation)
        db.session.commit()

        if not community.private:
            message = f"Hi there,\n\nI think you might appreciate this community, check it out: {current_app.config['SERVER_URL']}/c/{community.link()}.\n\n"
        else:
            message = f"Hi there,\n\nI think you might appreciate the private community called {community.display_name()} on {current_app.config['SERVER_NAME']}.\n\n"
        if recipient.is_local():
            if community.invitations <= INVITE_APPLY:
                message += f"If you'd like to join it use this link: {current_app.config['SERVER_URL']}/c/{community.link()}/subscribe."
            else:
                community_invite = create_invite_token(community, recipient, user)
                message += f"If you'd like to join it use this link: {current_app.config['SERVER_URL']}/community/{community.link()}/accept_invite/{community_invite}."
        else:
            if recipient.instance.software.lower() == 'piefed' or recipient.instance.software.lower() == 'pylova':
                if community.invitations <= INVITE_APPLY:
                    message += f"Join the community by going to https://{recipient.instance.domain}/c/{community.link()}@{community.ap_domain}/subscribe or if that doesn't work try pasting {community.lemmy_link()} into this form: https://{recipient.instance.domain}/community/add_remote."
                else:
                    community_invite = create_invite_token(community, recipient, user)
                    if community.local_only:
                        message += f"Join the community by going to {current_app.config['SERVER_URL']}/community/{community.link()}/accept_invite/{community_invite}. You need to be logged in to a {current_app.config['SERVER_NAME']} account for this."
                    else:
                        message += f"Join the community by going to https://{recipient.instance.domain}/community/{community.link()}@{community.ap_domain}/accept_invite/{community_invite} or if that doesn't work try pasting {community.lemmy_link()} into this form: https://{recipient.instance.domain}/community/add_remote."
            elif recipient.instance.software.lower() == 'lemmy' or recipient.instance.software.lower() == 'mbin':
                if community.invitations <= INVITE_APPLY:
                    message += f"Join the community by clicking 'Join' at https://{recipient.instance.domain}/c/{community.link()}@{community.ap_domain} or if that doesn't work try pasting {community.lemmy_link()} into your search function."
                else:
                    community_invite = create_invite_token(community, recipient, user)
                    message += f"Join the community by going to {current_app.config['SERVER_URL']}/community/{community.link()}/accept_invite/{community_invite}. You need to be logged in to a {current_app.config['SERVER_NAME']} account for this."
            else:
                message = flask.render_template('email/invite_to_community.txt', user=user, community=community,
                                          host=current_app.config['SERVER_NAME'])

        reply = chat_util.send_message(message, conversation.id, user)

        return 1 if reply else 0
    return 0


def create_invite_token(community, recipient, user) -> str:
    existing_invite = db.session.query(CommunityInvitation).filter(CommunityInvitation.community_id == community.id,
                                                                   CommunityInvitation.user_id == recipient.id).first()
    if existing_invite:
        return existing_invite.token
    else:
        community_invite = CommunityInvitation(token=gibberish(15), community_id=community.id,
                                               user_id=recipient.id, inviter_id=user.id)
        db.session.add(community_invite)
        db.session.commit()
        return community_invite.token


def invite_with_email(community_id: int, to: str, src, auth=None):
    if src == SRC_API:
        user_id = authorise_api_user(auth)
        user = db.session.get(User, user_id)
    else:
        user = current_user

    community: Community = db.session.query(Community).filter_by(id=community_id).one()
    if community.banned or not community.can_invite(user):
        return 0

    subscribe = 'subscribe'
    if community.invitations > INVITE_APPLY:
        subscribe = f'accept_invite/{user.lemmy_link()}'

    with primary_storefront():   # the invitee may not use the inviter's storefront
        host = storefront_url()
        custom = overridden('community_invite', {
            'inviter': Value(user.display_name()), 'community': Value(community.display_name()),
            'register_url': Value(f'{host}/auth/register'),
            'join_url': Value(f'{host}/c/{community.link()}/{subscribe}'), 'site_name': Value(mail_name())})
        message = flask.render_template('email/invite_to_community.txt', user=user, community=community,
                                        host=host, subscribe=subscribe)

    send_email(custom.subject if custom else f"{community.display_name()} on {current_app.config['SERVER_NAME']}",
               from_header(user.display_name(), current_app.config['MAIL_FROM']),
               [to], custom.text_body if custom else message,
               custom.html_body if custom else markdown_to_html(message))
    return 1


def apply_kind(community, kind, user) -> str | None:
    """Set `community.kind`; the error message, or None once applied. The kind changes only while the community has no
    posts, deleted ones included, and microblogs is never chosen. A community that becomes a video channel needs an
    owner Person for PeerTube: a NULL user_id becomes its first owner member, or else `user`."""
    if kind == community.kind:
        return None
    if not community.is_local():
        return 'only a local community has a kind'   # remote communities keep 'discussion'
    if kind not in COMMUNITY_KINDS_OFFERED:
        return 'kind must be one of ' + ', '.join(COMMUNITY_KINDS_OFFERED)
    if community.kind == COMMUNITY_KIND_MICROBLOGS:
        return 'the microblogs community keeps its kind'
    if db.session.query(Post.id).filter(Post.community_id == community.id).first() is not None:
        return 'kind can change only while the community has no posts'
    community.kind = kind
    if kind == COMMUNITY_KIND_VIDEO_CHANNEL and community.user_id is None:
        # CommunityMember has no id column: the earliest membership stands for the lowest id.
        first_owner = db.session.query(CommunityMember.user_id).filter_by(community_id=community.id, is_owner=True) \
            .order_by(CommunityMember.created_at, CommunityMember.user_id).first()
        community.user_id = first_owner.user_id if first_owner else user.id
    return None


def apply_podcast_category(community, value) -> str | None:
    """Set `community.podcast_category`; the error message, or None once applied. An empty value clears it."""
    if not value:
        community.podcast_category = None
        return None
    if value not in APPLE_PODCAST_CATEGORIES:
        return 'podcast_category must be one of the Apple Podcasts categories'
    community.podcast_category = value
    return None


def creation_restricted(user_id, site) -> bool:
    """Whether `site` keeps community creation to its admins and `user_id` may not make one there: the web's create page
    (app.community.routes.add_local) asks it, and so does every API's create (make_community)."""
    return site is not None and bool(site.community_creation_admin_only) and \
        not user_access('create local communities', user_id, on=permission_scope())


def make_community(input, src, auth=None, uploaded_icon_file=None, uploaded_banner_file=None):
    podcast_category = None
    kind = COMMUNITY_KIND_DISCUSSION   # the create form's kind is set by add_local, which does not come through here
    if src == SRC_API:
        kind = input.get('kind', COMMUNITY_KIND_DISCUSSION)
        podcast_category = input.get('podcast_category', '')
        input['name'] = slugify(input['name'], separator='_').lower()

        name = input['name']
        title = input['title']
        nsfw = input['nsfw']
        restricted_to_mods = input['restricted_to_mods']
        local_only = input['local_only']
        discussion_languages = input['discussion_languages']
        question_answer = input['question_answer']
        # .get keeps an older caller's input (without them) valid, at the model defaults
        ai_generated = input.get('ai_generated', False)
        downvote_accept_mode = input.get('downvote_accept_mode', DOWNVOTE_ACCEPT_ALL)
        # held to the edit form's choices, as an edit's is (_refuse_community_settings_the_form_would_not_offer)
        if downvote_accept_mode not in [value for value, label in EditCommunityForm.downvote_accept_modes]:
            raise Exception('downvote_accept_mode is not one of the allowed values')
        user = authorise_api_user(auth, return_type='model')
    else:
        if input.url.data.strip().lower().startswith('/c/'):
            input.url.data = input.url.data[3:]
        input.url.data = slugify(input.url.data.strip(), separator='_').lower()

        name = input.url.data
        title = input.community_name.data
        nsfw = input.nsfw.data
        restricted_to_mods = input.restricted_to_mods.data
        local_only = input.local_only.data
        discussion_languages = input.languages.data
        question_answer = input.question_answer.data
        ai_generated = input.ai_generated.data
        downvote_accept_mode = DOWNVOTE_ACCEPT_ALL   # AddCommunityForm does not offer it; the edit form does
        user = current_user

    if not user.verified or user.private_key is None:
        raise Exception("You can't create a community until your account is verified.")
    if src == SRC_API:   # the web's create page's rules, which its decorators and its own check apply there (add_local)
        if creation_restricted(user.id, g.get('site') or db.session.get(Site, 1)):
            raise Exception('Community creation has been restricted to admins on this site')
        if user.created_very_recently() and not user_access('exempt from account limits', user.id):
            raise Exception('Your account is too new to create a community')

    # slugify() answers '' for a name made entirely of characters it strips, and /c/ is no community's address.
    if not name:
        raise Exception('A community needs a name')

    if is_reserved_local_name(name):
        raise Exception('That name is reserved')
    # the community belongs to the domain the request is on, not the creator's
    home = current_storefront()
    # test user with this name doesn't already exist
    base_url = domain_base_url(home)
    ap_profile_id = base_url + '/u/' + name.lower()
    existing_user = User.query.filter_by(ap_profile_id=ap_profile_id).first() or \
        User.query.filter(local_named(User, name, home)).first()
    if existing_user:
        raise Exception('A User with that name already exists, so it cannot be used for a Community')
    # test community with this name doesn't already exist (it'll be reinforced by the DB, but check first anyway)
    ap_profile_id = base_url + '/c/' + name.lower()
    existing_community = db.session.query(Community).filter_by(ap_profile_id=ap_profile_id).first() or \
        db.session.query(Community).filter(local_named(Community, name, home)).first()
    if existing_community:
        raise Exception('community with that name already exists')

    private_key, public_key = RsaKeys.generate_keypair()
    community = Community(title=title, name=name, nsfw=nsfw, restricted_to_mods=restricted_to_mods,
                          local_only=local_only,
                          private_key=private_key, public_key=public_key,
                          ap_profile_id=ap_profile_id,
                          ap_public_url=base_url + '/c/' + name,
                          ap_followers_url=base_url + '/c/' + name + '/followers',
                          ap_domain=domain_authority(home), site_domain_id=home.id,
                          subscriptions_count=1, instance_id=instance_id_of(home), low_quality='memes' in name,
                          question_answer=question_answer, first_federated_at=utcnow(),
                          ai_generated=ai_generated, downvote_accept_mode=downvote_accept_mode,
                          kind=kind, user_id=user.id)
    if src == SRC_API:
        refusal = apply_podcast_category(community, podcast_category)
        if refusal is not None:
            raise Exception(refusal)
    try:
        db.session.add(community)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise Exception('Community with that name already exists')

    membership = CommunityMember(user_id=user.id, community_id=community.id, is_moderator=True, is_owner=True)
    db.session.add(membership)
    for language_choice in discussion_languages:
        language = db.session.get(Language, language_choice)
        if language:
            community.languages.append(language)
    # Always include the undetermined language, so posts with no language will be accepted
    undetermined = Language.query.filter(Language.code == 'und').first()
    if undetermined and undetermined.id not in discussion_languages:  # 'und' is seeded by cli init
        community.languages.append(undetermined)
    db.session.commit()

    community = edit_community(input, community, src, auth, uploaded_icon_file, uploaded_banner_file, from_scratch=True)

    # Fire plugin hook for new local community
    plugins.fire_hook("new_local_community", community)

    if src == SRC_API:
        return user.id, community.id
    else:
        return community.name


# An API caller passes only the settings it is changing.
COMMUNITY_SETTINGS = ('private', 'topic_id', 'theme', 'posting_warning', 'nsfl', 'ai_generated', 'invitations',
                      'new_mods_wanted', 'default_layout', 'default_post_type', 'downvote_accept_mode',
                      'post_url_type')


def _refuse_community_settings_the_form_would_not_offer(settings, community):
    """An API caller is held to the choices the web edit form offers."""
    choices = {'theme': community_theme_list(community.home_domain().id, community.theme), 'invitations': EditCommunityForm.joining_options,
               'default_layout': EditCommunityForm.layouts, 'default_post_type': EditCommunityForm.post_types,
               'downvote_accept_mode': EditCommunityForm.downvote_accept_modes,
               'post_url_type': EditCommunityForm.url_types}
    for key, offered in choices.items():
        if key in settings and settings[key] not in [value for value, label in offered]:
            raise Exception(f'{key} is not one of the allowed values')
    topic_id = settings.get('topic_id')
    if topic_id and topic_id > 0 and db.session.get(Topic, topic_id) is None:
        raise Exception('topic not found')


def hold_community_text(form, community, user) -> None:
    """A community's title, description and rules are its own moderators', not an instance role's, Admin included. For
    anyone else the form shows them read-only and holds the stored values, whatever a POST says. Call it before the form
    is validated: a disabled field is not submitted."""
    if community.is_moderator(user):
        return
    for name, value in (('title', community.title), ('description', community.description), ('rules', community.rules)):
        field = getattr(form, name, None)
        if field is not None:
            field.data = value
            field.render_kw = {**(field.render_kw or {}), 'disabled': True}
            field.description = _("Only this community's moderators can change this.")


def edit_community(input, community, src, auth=None, uploaded_icon_file=None, uploaded_banner_file=None, from_scratch=False):
    settings = {}
    link_base = object_base(community)   # a local-only host in its texts is stored on its federating base
    if src == SRC_API:
        title = input['title']
        description = canonicalise_text(input['description'], link_base)   # stored and federated, as rules are
        rules = input['rules']
        # the client may have read them on any storefront; stored and federated, they are on the community's domain
        # (canonical for the primary domain's)
        home_base = federating_base(community.home_domain())
        icon_url = link_on(input['icon_url'], home_base)
        banner_url = link_on(input['banner_url'], home_base)
        nsfw = input['nsfw']
        restricted_to_mods = input['restricted_to_mods']
        local_only = input['local_only']
        discussion_languages = input['discussion_languages']
        question_answer = input['question_answer']
        user = authorise_api_user(auth, return_type='model')
        refuse_non_http_images(icon_url, banner_url)
        settings = {key: input[key] for key in COMMUNITY_SETTINGS if key in input}
        _refuse_community_settings_the_form_would_not_offer(settings, community)

        description_html = markdown_to_html(description, link_base=link_base)

    elif not from_scratch:
        title = input.title.data
        description = piefed_markdown_to_lemmy_markdown(input.description.data, link_base)
        description_html = markdown_to_html(input.description.data, anchors_new_tab=False, link_base=link_base)
        rules = community.rules
        icon_url = banner_url = None
        nsfw = bool(input.nsfw.data and (g.site.enable_nsfw is not False or community.nsfw))
        restricted_to_mods = input.restricted_to_mods.data
        local_only = input.local_only.data
        discussion_languages = input.languages.data
        question_answer = input.question_answer.data
        settings = {'private': input.private.data, 'topic_id': input.topic.data,
                    'posting_warning': input.posting_warning.data, 'nsfl': input.nsfl.data,
                    'ai_generated': input.ai_generated.data, 'invitations': input.invitations.data,
                    'new_mods_wanted': input.new_mods_wanted.data, 'default_layout': input.default_layout.data,
                    'default_post_type': input.default_post_type.data,
                    'downvote_accept_mode': input.downvote_accept_mode.data,
                    'post_url_type': input.post_url_type.data,
                    'default_hashtag': input.default_hashtag.data}
        if 'theme' in input:   # the modern UI's edit form has none: Appearance sets it
            settings['theme'] = input.theme.data
        user = current_user

    else:
        title = input.community_name.data
        description = piefed_markdown_to_lemmy_markdown(input.description.data, link_base)
        rules = input.rules.data
        icon_url = process_upload(uploaded_icon_file, destination='communities') if uploaded_icon_file else None
        banner_url = process_upload(uploaded_banner_file, destination='communities') if uploaded_banner_file else None
        nsfw = input.nsfw.data
        restricted_to_mods = input.restricted_to_mods.data
        local_only = input.local_only.data
        discussion_languages = input.languages.data
        question_answer = input.question_answer.data
        user = current_user
        description_html = markdown_to_html(description, link_base=link_base)

    icon_url_changed = banner_url_changed = False

    if not from_scratch:
        if not can_moderate(community, user):
            raise Exception('incorrect_login')

        # hold_community_text's rule. A client that sends the text it read back unchanged is changing none of it.
        if src == SRC_API and not community.is_moderator(user) and any(
                (new or '') != (old or '') for new, old in ((title, community.title),
                                                            (description, community.description),
                                                            (rules, community.rules))):
            raise Exception('community_text_is_for_moderators')

        if src == SRC_API and 'kind' in input:
            refusal = apply_kind(community, input['kind'], user)
            if refusal is not None:
                raise Exception(refusal)

        if src == SRC_API and 'podcast_category' in input:
            refusal = apply_podcast_category(community, input['podcast_category'])
            if refusal is not None:
                raise Exception(refusal)

        # The API names its images by url; the web edit form replaces one only
        # when a file is uploaded, below.
        if src == SRC_API:
            # a stored URL of ours sent back as it was read on another of our hosts is the same file
            if community.icon_id and icon_url not in (community.icon.source_url,
                                                      link_on(community.icon.source_url, home_base)):
                if icon_url != community.icon.medium_url(base=home_base):
                    icon_url_changed = True
                    remove_file = db.session.get(File, community.icon_id)
                    if remove_file:   # while the community still names it: that is what makes it ours to remove
                        remove_file.delete_from_disk()
                    community.icon_id = None
                    if remove_file:
                        db.session.delete(remove_file)
            if not community.icon_id:
                icon_url_changed = True
            if community.image_id and banner_url not in (community.image.source_url,
                                                         link_on(community.image.source_url, home_base)):
                if banner_url != community.image.medium_url(base=home_base):
                    banner_url_changed = True
                    remove_file = db.session.get(File, community.image_id)
                    if remove_file:   # while the community still names it, as above
                        remove_file.delete_from_disk()
                    community.image_id = None
                    if remove_file:
                        db.session.delete(remove_file)
                    cache.delete_memoized(Community.header_image, community)
            if not community.image_id:
                cache.delete_memoized(Community.header_image, community)
                banner_url_changed = True
        db.session.execute(text('DELETE FROM "community_language" WHERE community_id = :community_id'),
                           {'community_id': community.id})

    if icon_url and (from_scratch or icon_url_changed) and is_image_url(icon_url):
        file = File(source_url=icon_url)
        db.session.add(file)
        db.session.commit()
        community.icon_id = file.id
        make_image_sizes(community.icon_id, 40, 250, 'communities', community.low_quality)
    if banner_url and (from_scratch or banner_url_changed) and is_image_url(banner_url):
        file = File(source_url=banner_url)
        db.session.add(file)
        db.session.commit()
        community.image_id = file.id
        make_image_sizes(community.image_id, 878, 1600, 'communities', community.low_quality)

    old_topic_id = community.topic_id
    if 'private' in settings or 'invitations' in settings:
        # A private community is local-only and kept out of the listings; one
        # that is not private takes anyone, so it has no joining process.
        private = settings.get('private', community.private)
        community.private = private
        if private:
            local_only = True
            community.show_popular = False
            community.show_all = False
            community.invitations = settings.get('invitations', community.invitations)
        else:
            community.invitations = 0
    if community.private:
        # An edit that names neither 'private' nor 'invitations' (an API's partial edit) skips the block above,
        # and must not open a private community to other servers through its local-only flag.
        local_only = True
    if 'topic_id' in settings:
        topic_id = settings['topic_id']
        community.topic_id = topic_id if topic_id and topic_id > 0 else None
    if 'posting_warning' in settings:
        community.posting_warning = sanitise_posting_warning(settings['posting_warning'])
    if 'nsfl' in settings and (g.site.enable_nsfl is not False or not settings['nsfl']):   # as in edit_feed
        community.nsfl = settings['nsfl']
    for key in ('theme', 'ai_generated', 'new_mods_wanted', 'default_layout', 'default_post_type',
                'downvote_accept_mode', 'post_url_type', 'default_hashtag'):
        if key in settings:
            setattr(community, key, settings[key])

    community.title = title
    community.description = description
    community.rules = canonicalise_text(rules, link_base)
    community.nsfw = nsfw
    community.description_html = description_html
    community.restricted_to_mods = restricted_to_mods
    community.local_only = local_only
    community.question_answer = question_answer
    db.session.commit()

    if src != SRC_API and not from_scratch:
        # Both new images are stored before anything old is touched: a banner save_banner_file refuses (its 400) deletes
        # the icon just stored for it, and the old files go only once the new ones are committed.
        new_icon = new_banner = None
        if uploaded_icon_file and uploaded_icon_file.filename != '':
            new_icon = save_icon_file(uploaded_icon_file)
        if uploaded_banner_file and uploaded_banner_file.filename != '':
            try:
                new_banner = save_banner_file(uploaded_banner_file)
            except Exception:
                if new_icon:
                    new_icon.delete_from_disk(purge_cdn=False)
                raise
        replaced = []
        if new_icon:
            if community.icon_id:
                replaced.append(db.session.get(File, community.icon_id))
            community.icon = new_icon
        if new_banner:
            if community.image_id:
                replaced.append(db.session.get(File, community.image_id))
            community.image = new_banner
            cache.delete_memoized(Community.header_image, community)
        for old_file in replaced:
            db.session.delete(old_file)
        db.session.commit()
        for old_file in replaced:
            old_file.delete_from_disk()

    if community.topic_id != old_topic_id:
        if community.topic_id:
            community.topic.num_communities = community.topic.communities.count()
        if old_topic_id:
            old_topic = db.session.get(Topic, old_topic_id)  # no None check: the FK on community.topic_id guarantees the row
            old_topic.num_communities = old_topic.communities.count()
        db.session.commit()

    if not from_scratch:
        for language_choice in discussion_languages:
            language = db.session.get(Language, language_choice)
            if language:
                community.languages.append(language)
        # Always include the undetermined language, so posts with no language will be accepted
        undetermined = Language.query.filter(Language.code == 'und').first()
        if undetermined and undetermined.id not in discussion_languages:  # 'und' is seeded by cli init
            community.languages.append(undetermined)
        db.session.commit()

        task_selector('edit_community', user_id=user.id, community_id=community.id)

    cache.delete_memoized(community_membership, user, community)
    cache.delete_memoized(joined_communities, user.id)
    cache.delete_memoized(moderating_communities, user.id)
    cache.delete_memoized(community_membership_private, user.id)

    if from_scratch:
        return community
    else:
        return user.id


def subscribe_community(community_id: int, subscribe, src, auth=None):
    community = db.session.query(Community).filter_by(id=community_id, banned=False).one()
    user_id = authorise_api_user(auth) if src == SRC_API else current_user.id

    if src == SRC_WEB:
        subscribe = False if community.notify_new_posts(user_id) else True

    existing_notification = NotificationSubscription.query.filter_by(entity_id=community_id, user_id=user_id,
                                                                     type=NOTIF_COMMUNITY).first()
    if subscribe == False:
        if existing_notification:
            db.session.delete(existing_notification)
            db.session.commit()
        else:
            msg = 'A subscription for this community did not exist.'
            if src == SRC_API:
                raise Exception(msg)
            else:
                flash(_(msg))

    else:
        if existing_notification:
            msg = 'A subscription for this community already existed.'
            if src == SRC_API:
                raise Exception(msg)
            else:
                flash(_(msg))
        else:
            if community_id in communities_banned_from(user_id):
                msg = 'You are banned from this community.'
                if src == SRC_API:
                    raise Exception(msg)
                else:
                    flash(_(msg))
            else:
                new_notification = NotificationSubscription(
                    name=shorten_string(_('New posts in %(community_name)s', community_name=community.title)),
                    user_id=user_id, entity_id=community_id, type=NOTIF_COMMUNITY)
                db.session.add(new_notification)
                db.session.commit()

    if src == SRC_API:
        return user_id
    else:
        return render_template('community/_notification_toggle.html', community=community)


def favorite_community(community_id: int, subscribe, src, auth=None):
    community = db.session.query(Community).filter_by(id=community_id, banned=False).one()
    user_id = authorise_api_user(auth) if src == SRC_API else current_user.id

    if src == SRC_WEB:
        subscribe = False if community_id in favorite_communities(user_id) else True

    existing_fave = CommunityFavorite.query.filter_by(community_id=community_id, user_id=user_id).first()
    if subscribe == False:
        if existing_fave:
            db.session.delete(existing_fave)
            db.session.commit()
        else:
            msg = 'A favorite for this community did not exist.'
            if src == SRC_API:
                raise Exception(msg)
            else:
                flash(_(msg))

    else:
        if existing_fave:
            msg = 'A favorite for this community already existed.'
            if src == SRC_API:
                raise Exception(msg)
            else:
                flash(_(msg))
        else:
            if community_id in communities_banned_from(user_id):
                msg = 'You are banned from this community.'
                if src == SRC_API:
                    raise Exception(msg)
                else:
                    flash(_(msg))
            else:
                new_notification = CommunityFavorite(community_id=community_id,user_id=user_id)
                db.session.add(new_notification)
                db.session.commit()

    cache.delete_memoized(favorite_communities, user_id)

    if src == SRC_API:
        return user_id
    else:
        return render_template('community/_notification_toggle.html', community=community)


def delete_community(community_id: int, src, auth=None):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
    else:
        user = current_user

    community = db.session.get(Community, community_id) or abort(404)
    # the owner and instance admins only, as the web route community_delete requires
    if not (community.is_owner(user) or user_access('administer all communities', user.id, on=community)):
        raise Exception('incorrect_login')
    if not community.is_local():
        raise Exception('Only local communities can be deleted')

    """
    Soft-deleting communities needs some attention.
    There isn't a 'deleted' column in the table - I'm just going to use 'banned' for now
    This will fed out the delete, but incoming activity for community deletion isn't understood
    Posts and replies in a deleted community shouldn't be soft-deleted, because without knowing why they were deleted, it's not possible to know if they should be restored if the community is restored
    For 7 days, the API should just return 'error' if the post is part of a deleted community (it doesn't atm)
    After 7 days, the community can be hard-deleted (and it's dependencies with it). This suggests there needs to be a 'deleted' column and a 'deleted_at' column (and maybe a 'deleted_by' column, so a mod can't restore a community deleted by an admin)
    """

    community.banned = True
    db.session.commit()
    task_selector('delete_community', user_id=user.id, community_id=community.id)

    if src == SRC_API:
        return user.id


def restore_community(community_id: int, src, auth=None):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
    else:
        user = current_user

    community = db.session.get(Community, community_id) or abort(404)
    if not (community.is_owner(user) or user_access('administer all communities', user.id, on=community)):
        raise Exception('incorrect_login')
    if not community.is_local():
        raise Exception('Only local communities can be restored')
    if db.session.get(CommunityDeletion, community.id) is not None:   # only an admin restores it
        raise Exception('Deleted by an admin: an admin can restore it from the Communities list')

    """
    same comments as in delete_community
    """

    community.banned = False
    db.session.commit()
    task_selector('restore_community', user_id=user.id, community_id=community.id)

    if src == SRC_API:
        return user.id


def add_mod_to_community(community_id: int, person_id: int, src, auth=None):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
    else:
        user = current_user

    # a row hidden here is as one nobody holds: the same NoResultFound
    community = one_here(db.session.query(Community).filter_by(id=community_id), Community)
    new_moderator = one_here(User.query.filter_by(id=person_id, banned=False), User)
    if not community.is_owner(user) and not user_access('moderate all communities', user.id, on=community):
        raise Exception('no_permission')
    # a local-only account does not exist to other servers, so it cannot moderate a community they follow
    if user_local_only(new_moderator) and not community_local_only(community):
        raise Exception('local_only_moderator')

    existing_member = db.session.query(CommunityMember).filter(CommunityMember.user_id == new_moderator.id,
                                                   CommunityMember.community_id == community_id).first()
    if existing_member:
        existing_member.is_moderator = True
    else:
        new_member = CommunityMember(community_id=community_id, user_id=new_moderator.id, is_moderator=True)
        db.session.add(new_member)
        community.count_subscriber(new_moderator, 1)
    db.session.commit()
    if src == SRC_WEB:
        flash(_('Moderator added'))

    # Notify new mod
    if new_moderator.is_local():
        targets_data = {'gen': '0', 'community_id': community.id}
        with force_locale(get_recipient_language(new_moderator.id)):
            notify = Notification(title=gettext('You are now a moderator of %(name)s', name=community.display_name()),
                                  url=f'/community/{community.id}', user_id=new_moderator.id,
                                  author_id=user.id, notif_type=NOTIF_NEW_MOD,
                                  subtype='new_moderator',
                                  targets=targets_data)
            new_moderator.unread_notifications += 1
            db.session.add(notify)
            db.session.commit()
    else:
        # for remote users, send a chat message to let them know
        existing_conversation = Conversation.find_existing_conversation(recipient=new_moderator,
                                                                        sender=user)
        if not existing_conversation:
            existing_conversation = Conversation(user_id=user.id)
            existing_conversation.members.append(new_moderator)
            existing_conversation.members.append(user)
            db.session.add(existing_conversation)
            db.session.commit()
        server = current_app.config['SERVER_NAME']
        chat_util.send_message(f"Hi there. I've added you as a moderator to the community !{community.name}@{server}.",
                     existing_conversation.id, user=user)

    add_to_modlog('add_mod', actor=user, target_user=new_moderator, community=community, link_text=new_moderator.display_name(),
                    link=new_moderator.link())

    # Flush cache
    cache.delete_memoized(moderating_communities, new_moderator.id)
    cache.delete_memoized(joined_communities, new_moderator.id)
    cache.delete_memoized(community_moderators, community_id)
    cache.delete_memoized(moderating_communities_ids, new_moderator.id)
    cache.delete_memoized(moderating_communities_ids_all_users)
    cache.delete_memoized(Community.moderators, community)
    cache.delete_memoized(alpha_views.cached_modlist_for_community)
    delete_memoized_everywhere(alpha_views.cached_modlist_for_user, new_moderator)

    task_selector('add_mod', user_id=user.id, mod_id=person_id, community_id=community_id)

    if src == SRC_API:
        return user.id


def remove_mod_from_community(community_id: int, person_id: int, src, auth=None):
    if src == SRC_API:
        user = authorise_api_user(auth, return_type='model')
    else:
        user = current_user

    # a row hidden here is as one nobody holds: the same NoResultFound
    community = one_here(db.session.query(Community).filter_by(id=community_id), Community)
    old_moderator = one_here(User.query.filter_by(id=person_id), User)
    if not community.is_owner(user) and not user_access('moderate all communities', user.id, on=community):
        raise Exception('incorrect_login')

    existing_member = db.session.query(CommunityMember).filter(
        CommunityMember.user_id == old_moderator.id,
        CommunityMember.community_id == community_id,
        or_(CommunityMember.is_moderator == True,
            CommunityMember.is_owner == True)).first()
    if existing_member:
        if existing_member.is_owner and community.num_owners() == 1:
            msg = ('A community must have one or more owners. Make someone '
                   'else an owner before removing this owner.')
            if src == SRC_API:
                raise Exception(msg)
            else:
                flash(_(msg), 'error')
                return
        existing_member.is_moderator = False
        existing_member.is_owner = False
        db.session.commit()
    else:
        msg = 'That user is not a moderator of this community.'
        if src == SRC_API:
            raise Exception(msg)
        else:
            flash(_(msg), 'warning')
            return

    if src == SRC_WEB:
        flash(_('Moderator removed'))

    add_to_modlog('remove_mod', actor=user, target_user=old_moderator, community=community, link_text=old_moderator.display_name(),
                    link=old_moderator.link())

    # Flush cache
    cache.delete_memoized(moderating_communities, old_moderator.id)
    cache.delete_memoized(joined_communities, old_moderator.id)
    cache.delete_memoized(community_moderators, community_id)
    cache.delete_memoized(moderating_communities_ids, old_moderator.id)
    cache.delete_memoized(moderating_communities_ids_all_users)
    cache.delete_memoized(Community.moderators, community)
    cache.delete_memoized(alpha_views.cached_modlist_for_community)
    delete_memoized_everywhere(alpha_views.cached_modlist_for_user, old_moderator)

    task_selector('remove_mod', user_id=user.id, mod_id=person_id, community_id=community_id)

    if src == SRC_API:
        return user.id


def comm_flair_ap_format(flair: CommunityFlair | int | str) -> dict | None:
    if isinstance(flair, int):
        flair = db.session.get(CommunityFlair, flair)
    elif isinstance(flair, str):
        flair = CommunityFlair.query.filter_by(ap_id=flair).first()
    
    if not flair:
        return
    
    flair_dict = {}
    flair_dict["type"] = "CommunityPostTag"
    
    if not flair.ap_id:
        ap_id = flair.get_ap_id()
        if not ap_id:
            return
    
    flair_dict["id"] = flair.ap_id
    flair_dict["preferredUsername"] = flair.flair
    flair_dict["textColor"] = flair.text_color
    flair_dict["backgroundColor"] = flair.background_color
    flair_dict["blurImages"] = flair.blur_images

    return flair_dict


def may_make_owner(community: Community, actor: User, user: User) -> bool:
    """Whether `actor` may make `user`, one of `community`'s moderators, an owner too: an owner of it, or a holder of
    'moderate all communities' that reaches it (the web's community_make_owner)."""
    return (community.is_owner(actor) or user_access('moderate all communities', actor.id, on=community)) \
        and community.is_moderator(user)


def make_owner(community: Community, actor: User, user: User) -> None:
    """`user` owns `community` as well as moderating it; the caller has asked may_make_owner."""
    membership = CommunityMember.query.filter(CommunityMember.community_id == community.id,
                                              CommunityMember.user_id == user.id).first()
    membership.is_owner = True
    db.session.commit()
    for person in (actor, user):
        cache.delete_memoized(moderating_communities, person.id)
        cache.delete_memoized(moderating_communities_ids, person.id)
        cache.delete_memoized(joined_communities, person.id)
    cache.delete_memoized(moderating_communities_ids_all_users)
    cache.delete_memoized(community_moderators, community.id)
    cache.delete_memoized(Community.moderators, community)
    cache.delete_memoized(alpha_views.cached_modlist_for_community)
    delete_memoized_everywhere(alpha_views.cached_modlist_for_user, user)


def show_in_all(community: Community, actor: User, shown: bool) -> None:
    """List `community` in the All feed or leave it out of it, as the admin community page's 'Show in All' does: for a
    holder of 'administer communities pages' that reaches it. Raises Exception('not_an_admin') for anyone else."""
    if not user_access('administer communities pages', actor.id, on=community):
        raise Exception('not_an_admin')
    community.show_all = shown
    db.session.commit()


def report_community(community: Community, reporter: User, reasons: str, description: str) -> Report:
    """A report of `community` by `reporter`, as the community's report page makes one (and Lemmy 1.0's
    community/report), and its notification to the instance's admin."""
    # the report's display names are what admin/reports/community_report.html reads
    targets_data = {'gen': '0',
                    'suspect_community_id': community.id,
                    'suspect_community_name': community.stored_link(),
                    'reporter_id': reporter.id,
                    'reporter_user_name': reporter.stored_link()}
    report = Report(reasons=reasons, description=description, type=REPORT_TYPE_COMMUNITY, reporter_id=reporter.id,
                    suspect_community_id=community.id, source_instance_id=reporter.instance_id, targets=targets_data)
    db.session.add(report)
    db.session.commit()

    targets_data['report_id'] = report.id
    report.targets = targets_data

    admins = [db.session.get(User, 1) or abort(404)]
    for admin in admins:
        with force_locale(get_recipient_language(admin.id)):
            notification = Notification(user_id=admin.id, title=gettext('A community has been reported'),
                                        url=community.local_url(),
                                        author_id=reporter.id, notif_type=NOTIF_REPORT,
                                        subtype='community_reported',
                                        targets=targets_data)
            db.session.add(notification)
            admin.unread_notifications += 1
    db.session.commit()
    return report


def refuse_community_address(typed: str) -> tuple[str, str | None]:
    """The address a new local community asks for, checked by the website's create form's rules (AddCommunityForm,
    which calls this) and the C2S API's Create of a Group alike: a leading `/c/` taken off, letters, numbers and
    underscores only, slugified and lower-cased, not reserved, and not already the name of a local community,
    blocklist, person or feed on this domain. Returns the address as it stands when the checks stop, which the form
    shows again, and the words of the rule it breaks, or None when it is free (the address is then as `add_local`
    stores it)."""
    value = typed
    if value.strip().lower().startswith('/c/'):
        value = value.strip()[3:]
    if value.strip() == '':
        return value, _l('Url is required.')
    if '-' in value.strip():
        return value, _l('- cannot be in Url. Use _ instead?')
    # fullmatch: `$` would match before a trailing newline
    if not re.fullmatch(r'^[a-zA-Z0-9_]+$', value):
        return value, _l('Community urls can only contain letters, numbers, and underscores.')
    # Normalised to the exact value add_local stores: after the character rules, which must see what was typed, and
    # before the uniqueness checks, as slugify changes names those rules accept ('__general__').
    value = slugify(value.strip(), separator='_').lower()
    if value == '':
        return value, _l('Url is required.')
    if is_reserved_local_name(value):
        return value, _l('This name is reserved.')
    domain = current_storefront()
    if Community.query.filter(local_named(Community, value.strip(), domain)).first() is not None:
        return value, _l('A community with this url already exists.')
    if Blocklist.query.filter(Blocklist.machine_name == value.strip().lower(), Blocklist.ap_id.is_(None)).first() \
            is not None:
        return value, _l('A blocklist with this url already exists.')
    user = User.query.filter(local_named(User, value.strip(), domain)).first()
    if user is not None:
        return value, _l('This name was used in the past and cannot be reused.') if user.deleted else \
            _l('This name is in use already.')
    if Feed.query.filter(local_named(Feed, value.strip(), domain)).first() is not None:
        return value, _l('This name is in use already.')
    return value, None


def create_local_community(values: dict, user: User, site: Site, icon: File | None = None,
                           banner: File | None = None) -> Community:
    """A new local community, made as the website's create page (`add_local`) makes it, which calls this, as does the
    C2S API's Create of a Group. `values` holds what the create form submits, already checked (the address by
    refuse_community_address): `title`, `name`, `description` (Markdown), `posting_warning`, `theme`, `nsfw`, `nsfl`,
    `local_only`, `private`, `invitations`, `ai_generated`, `question_answer`, `kind`, `podcast_category` and
    `languages` (ids), and, where the caller offers them, `restricted_to_mods` and `new_mods_wanted`. `icon` and
    `banner` are pictures already stored for it.

    As the website does: a private community is local only and kept off Popular and All; a local-only one has no keys,
    and one that is not keeps no joining process; NSFL only where `site` allows it; the meme names low quality where
    the site says so; `user` its owner; the languages plus the undetermined one; the `new_local_community` plugin hook;
    and the caches of `user`'s memberships cleared. Whether it is then announced is for the caller (`publicized`)."""
    show_popular = True
    show_all = True
    local_only = values['local_only']
    invitations = values['invitations']
    if values['private']:
        local_only = True
        show_popular = False
        show_all = False
        private = True
    else:
        private = False
    if local_only:
        private_key = None
        public_key = None
    else:
        private_key, public_key = RsaKeys.generate_keypair()
        invitations = 0
    home = current_storefront()  # the domain it is created on, not the creator's
    base_url = domain_base_url(home)
    name = values['name']
    community = Community(title=values['title'], name=name,
                          description=piefed_markdown_to_lemmy_markdown(values['description'], federating_base(home)),
                          theme=values['theme'], nsfw=values['nsfw'], private_key=private_key,
                          nsfl=values['nsfl'] and site.enable_nsfl is not False,
                          public_key=public_key,
                          description_html=markdown_to_html(values['description'], link_base=federating_base(home)),
                          local_only=local_only, posting_warning=sanitise_posting_warning(values['posting_warning']),
                          private=private, invitations=invitations,
                          show_popular=show_popular, show_all=show_all,
                          ap_profile_id=base_url + '/c/' + name.lower(),
                          ap_public_url=base_url + '/c/' + name,
                          ap_followers_url=base_url + '/c/' + name + '/followers',
                          ap_moderators_url=base_url + '/c/' + name + '/moderators',
                          ap_domain=domain_authority(home), site_domain_id=home.id,
                          subscriptions_count=1, instance_id=instance_id_of(home), ai_generated=values['ai_generated'],
                          low_quality=('memes' in name or 'shitpost' in name) and
                                      get_setting('meme_comms_low_quality', False),
                          question_answer=values['question_answer'], first_federated_at=utcnow(),
                          kind=values['kind'], user_id=user.id)
    for column in ('restricted_to_mods', 'new_mods_wanted'):
        if column in values:
            setattr(community, column, values[column])
    apply_podcast_category(community, values['podcast_category'])
    if icon:
        community.icon = icon
    if banner:
        community.image = banner
    db.session.add(community)
    db.session.commit()
    membership = CommunityMember(user_id=user.id, community_id=community.id, is_moderator=True, is_owner=True)
    db.session.add(membership)
    for language_choice in values['languages']:
        community.languages.append(db.session.get(Language, language_choice))
    # Always include the undetermined language, so posts with no language will be accepted
    community.languages.append(Language.query.filter(Language.code == 'und').first())
    db.session.commit()

    plugins.fire_hook("new_local_community", community)

    cache.delete_memoized(community_membership, user, community)
    cache.delete_memoized(joined_communities, user.id)
    cache.delete_memoized(moderating_communities, user.id)
    cache.delete_memoized(community_membership_private, user.id)
    from app.main.util import sidebar_new_communities  # cycle: importing app.main runs app.main.routes, which reaches app.activitypub.routes, which imports this module
    cache.delete_memoized(sidebar_new_communities, user.id)
    return community


def publicized(community: Community, wanted: bool) -> bool:
    """Whether a community just made is announced (app.community.util.publicize_community), as the website's create
    page decides it: only when its maker asked (`wanted`), never for a local-only community or one whose title holds
    "test"."""
    return not community.local_only and bool(wanted) and 'test' not in community.title.lower()


# The words for a refused removal of a community's last owner, the website's and the API's
LAST_OWNER = 'A community must have one or more owners. Make someone else an owner before removing this owner.'


def may_remove_owner(community: Community, actor: User, user: User) -> bool:
    """Whether `actor` may take `user`'s ownership of `community` away, in the website's three cases: a holder of
    'moderate all communities' that reaches it, of an owner; an owner, of a moderator who is not one; an owner, of
    themselves."""
    return bool((user_access('moderate all communities', actor.id, on=community) and community.is_owner(user)) or
                (community.is_owner(actor) and community.is_moderator(user) and not community.is_owner(user)) or
                (community.is_owner(actor) and user.id == actor.id))


def remove_owner(community: Community, actor: User, user: User) -> bool:
    """`user` no longer owns `community` but still moderates it, as the website's Remove owner button does; the caller
    has asked may_remove_owner. False, with nothing changed, when the community has only one owner (LAST_OWNER)."""
    if community.num_owners() == 1:
        return False
    membership = CommunityMember.query.filter(CommunityMember.community_id == community.id,
                                              CommunityMember.user_id == user.id).first()
    membership.is_owner = False
    db.session.commit()
    for person in (actor, user):
        cache.delete_memoized(moderating_communities, person.id)
        cache.delete_memoized(moderating_communities_ids, person.id)
    cache.delete_memoized(moderating_communities_ids_all_users)
    for person in (actor, user):
        cache.delete_memoized(joined_communities, person.id)
    cache.delete_memoized(community_moderators, community.id)
    cache.delete_memoized(Community.moderators, community)
    cache.delete_memoized(alpha_views.cached_modlist_for_community)
    delete_memoized_everywhere(alpha_views.cached_modlist_for_user, user)
    return True
