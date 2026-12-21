from collections import Counter

from app.profiles import PROFILE_KEYS
from app.shared.tasks.people import federate_profile
from flask import current_app, abort
from flask_smorest import abort as api_abort
from flask_login import current_user
from furl import furl
from sqlalchemy import and_, asc, false, text, desc, func, select
from sqlalchemy.orm.exc import NoResultFound
import jwt
from datetime import datetime

from app.extensions import db, cache
from app.rfc3339 import utc_z
from app.bearer import bearer_credentials
from app.shared.post_images import make_image_sizes
from app.activitypub.objects import normalise_actor_string
from app.api.alpha.utils.post import get_post_list
from app.api.alpha.utils.reply import get_reply_list
import app.reads.users as reads_users
from app.api.alpha.views import user_view, reply_view, post_view, community_view, topic_view, feed_view, domain_view, \
    instance_view, flair_view, filter_view
# The module, not the name: app.auth.util reaches this file, through the activitypub and api blueprints, before
# find_user is defined (import cycle: app.auth.util)
import app.auth.util as auth_util
from app.api.alpha.utils.community import a_ban_expiry
from app.api.alpha.utils.found import a_community, a_feed, a_person
from app.api.alpha.utils.post import a_visible_post
from app.api.alpha.utils.reply import a_visible_reply
from app.hidden_routes import hidden_by_read_state, hidden_notifications, hidden_unread, notification_hidden
from app.local_only import without_hidden_here, without_hidden_messages, without_local_only_actors
from app.constants import *
from app.federation_urls import owner_base
from app.onion import stamp_activity
from app.onion_guard import onion_login_gate, onion_login_succeeded, onion_wait_message
from app.models import Conversation, ChatMessage, Notification, PostReply, User, Post, Community, File, UserFlair, \
    user_file, UserExtraField, UserNote, RevokedToken, utcnow, _as_url, dummy_password_hash, verify_password_hash, \
    NotificationSubscription, Topic, Feed, CommunityMember, UserBlock, CommunityBlock, Domain, DomainBlock, Instance, \
    InstanceBlock, CommunityFlair, CommunityFlairBlock, Filter
# The modules, not the names: each of app.shared.user, .post, .reply, .feed, .community and .topic reaches this file
# through a blueprint package before they are defined (import cycles: app.shared.*)
import app.shared.user as shared_user
import app.shared.post as shared_post
import app.shared.reply as shared_reply
import app.shared.feed as shared_feed
import app.shared.community as shared_community
import app.shared.topic as shared_topic
import app.shared.auth as shared_auth   # a module import: app.shared.auth reaches app.api.alpha.routes, which reaches this module
from app.utils import authorise_api_user, in_sorted_list, user_in_restricted_country, user_access, user_notes
from app.utils import captcha_enabled, create_captcha, markdown_to_html, log_login_failure
from app.utils import moderating_communities_ids, communities_banned_from, joined_or_modding_communities, \
    blocked_communities, blocked_or_banned_instances, subscribed_feeds, user_filters_home, user_filters_posts, \
    user_filters_replies, filtered_out_communities
from app.onion import is_onion_request
from app.visibility import visible_to_clause
from app.storefront import canonicalise_text, link_on, storefront_link


from app.permissions import ban_refusal, unban_refusal
def get_user(auth, data):
    if 'person_id' not in data and 'username' not in data:
        raise Exception('person_id or username required')
    if 'person_id' in data:
        person = int(data['person_id'])
    elif 'username' in data:
        username = data['username']
        if '@' not in username:   # a bare name is the storefront's account
            name, ap_domain, remote_named = username, None, None
        else:
            name, ap_domain = normalise_actor_string(username)   # both lowercased
            if not name or not ap_domain:
                raise Exception('invalid_request')
            # the remote arm, which tests/test_local_name_lookups.py allows here; a hosted domain's name is its own
            remote_named = and_(func.lower(User.user_name) == name, func.lower(User.ap_domain) == ap_domain)
        person = reads_users.person_named(name, ap_domain, remote_named)   # hidden here or nobody's: one answer (F6)
        data['person_id'] = person.id
    include_content = data['include_content'] if 'include_content' in data else False
    saved_only = data['saved_only'] if 'saved_only' in data else False
    if 'limit' not in data:
        data['limit'] = 20

    user_details = None
    user_id = None
    if auth:
        user_details = authorise_api_user(auth, return_type='dict')
        if user_details:
            user_id = user_details['id']
        auth = None  # avoid authenticating user again in get_post_list and get_reply_list

    # bit unusual. have to help construct the json here rather than in views, to avoid circular dependencies
    if include_content or saved_only:
        if saved_only:
            del data['person_id']
        post_list = get_post_list(auth, data, user_id)
        reply_list = get_reply_list(auth, data, user_details)
    else:
        post_list = {'posts': []}
        reply_list = {'comments': []}

    if isinstance(person, int):
        person = reads_users.person_by_id(person, user_id is not None)
    else:
        reads_users.refuse_hidden_person(person, user_id is not None)
    user_json = user_view(user=person, variant=3, user_id=user_id)
    user_json['posts'] = post_list['posts']
    user_json['comments'] = reply_list['comments']
    return user_json


def get_user_details(auth):
    person = authorise_api_user(auth, return_type='model')

    user_json = user_view(user=person, variant=6, user_id=person.id)

    return user_json


def get_user_list(auth, data):
    # only support 'api/alpha/search?q&type_=Users&sort=Top&listing_type=Local&page=1&limit=15' for now
    # (enough for instance view)

    type = data['type_'] if 'type_' in data else "All"
    page = int(data['page']) if 'page' in data else 1
    sort = data['sort'] if 'sort' in data else "Hot"
    limit = int(data['limit']) if 'limit' in data else 10

    query = data['q'] if 'q' in data else ''

    if limit > current_app.config["PAGE_LENGTH"]:
        limit = current_app.config["PAGE_LENGTH"]

    user_id = authorise_api_user(auth) if auth else None

    users = reads_users.person_listing(user_id, reads_users.People(scope=type, search=query, sort=sort))
    users = users.paginate(page=page, per_page=limit, error_out=False)

    counts = reads_users.listable_counts(users.items, user_id)   # the page's counts in one statement
    user_list = []
    for user in users:
        user_list.append(user_view(user, variant=2, stub=True, user_id=user_id, counted=counts[user.id]))
    list_json = {
        "users": user_list,
        'next_page': str(users.next_num) if users.next_num else None
    }

    return list_json


def post_user_block(auth, data):
    person_id = a_person(data['person_id']).id   # hidden here or nobody's: one answer (follow-up F6)
    block = data['block']

    user_id = shared_user.block_another_user(person_id, SRC_API, auth) if block else shared_user.unblock_another_user(person_id, SRC_API, auth)
    user_json = user_view(user=person_id, variant=4, user_id=user_id)
    return user_json


def get_user_unread_count(auth):
    user = authorise_api_user(auth, return_type='model')
    unread_replies = unread_messages = unread_mentions = 0
    unread_notifications = user.unread_notifications
    if unread_notifications > 0:
        # counted in SQL, less those about something hidden here, which count nowhere (follow-up F6, R4)
        counts = Counter({(notif_type, subtype): count for notif_type, subtype, count in db.session.execute(
            select(Notification.notif_type, Notification.subtype, func.count()).where(
                Notification.user_id == user.id, Notification.read.is_(False)).group_by(
                Notification.notif_type, Notification.subtype))})
        hidden = hidden_unread(user.id)
        counts.subtract(hidden)

        def counted(notif_type, subtype):
            return max(0, counts[(notif_type, subtype)])
        unread_replies = counted(NOTIF_REPLY, 'new_reply_on_followed_comment') + \
            counted(NOTIF_POST, 'top_level_comment_on_followed_post')
        unread_mentions = counted(NOTIF_MENTION, 'comment_mention') + counted(NOTIF_MENTION, 'post_mention')
        unread_notifications = max(0, unread_notifications - sum(hidden.values()))
    # the messages themselves, notified or not: a message request or a muted conversation's message makes no
    # notification but is listed unread (spec 2026-11-10-pixelfed-app-design §6)
    unread_messages = without_hidden_messages(ChatMessage.query.filter_by(recipient_id=user.id, read=False)).count()

    # "other" is things like reports and activity alerts that this endpoint isn't really intended to support

    unread_count = {
        "replies": unread_replies,
        "mentions": unread_mentions,
        "private_messages": unread_messages,
        "other": max(0, unread_notifications - unread_replies - unread_messages - unread_mentions)
    }

    return unread_count


def get_user_replies(auth, data, mentions=False):
    page = int(data['page']) if 'page' in data else 1
    limit = int(data['limit']) if 'limit' in data else 10
    sort = data['sort'] if 'sort' in data else "New"
    unread_only = data['unread_only'] if 'unread_only' in data else True

    if limit > current_app.config["PAGE_LENGTH"]:
        limit = current_app.config["PAGE_LENGTH"]

    user_details = authorise_api_user(auth, return_type='dict')
    user_id = user_details['id']

    all_comment_ids = []
    read_comment_ids = []
    if unread_only:
        if not mentions:
            query = "SELECT targets FROM notification WHERE user_id = :user_id and \
                    (subtype = 'new_reply_on_followed_comment' or subtype = 'top_level_comment_on_followed_post')"
        else:
            query = "SELECT targets FROM notification WHERE user_id = :user_id and subtype = 'comment_mention'"
        query += " AND read = false"
        targets = db.session.execute(text(query), {'user_id': user_id}).scalars()

        for target in targets:
            if 'comment_id' in target:
                all_comment_ids.append(target['comment_id'])
    else:
        if not mentions:
            query = "SELECT targets, read FROM notification WHERE user_id = :user_id and \
                    (subtype = 'new_reply_on_followed_comment' or subtype = 'top_level_comment_on_followed_post')"
        else:
            query = "SELECT targets, read FROM notification WHERE user_id = :user_id and subtype = 'comment_mention'"
        results = db.session.execute(text(query), {'user_id': user_id}).all()

        for result in results:
            # result[0] = Notification.targets
            # result[1] = Notification.read
            # D1184. The second append had no membership test, while the one
            # above it does -- so a notification of the right subtype whose
            # `targets` carry no `comment_id` broke the whole endpoint:
            # `KeyError: 'comment_id'`, measured as PROBE bg3 and bg4. The
            # column is a free-form JSON dict and several subtypes write
            # different keys into it.
            if 'comment_id' in result[0]:
                all_comment_ids.append(result[0]['comment_id'])
                if result[1] == True:
                    read_comment_ids.append(result[0]['comment_id'])

    replies = without_hidden_here(PostReply.query.filter(PostReply.id.in_(all_comment_ids),
                                                         visible_to_clause(PostReply, user_id)),
                                  PostReply, True)   # none hidden here (follow-up F6)
    if sort == "Hot":
        replies = replies.order_by(desc(PostReply.ranking)).order_by(desc(PostReply.posted_at))
    elif sort == "Top":
        replies = replies.order_by(desc(PostReply.up_votes - PostReply.down_votes))
    elif sort == 'Old':
        replies = replies.order_by(PostReply.posted_at)
    else:
        replies = replies.order_by(desc(PostReply.posted_at))
    replies = replies.paginate(page=page, per_page=limit, error_out=False)

    reply_list = []
    recipient = user_view(user=user_id, variant=1)
    for reply in replies:
        vote_effect = 0
        if in_sorted_list(user_details['upvoted_reply_ids'], reply.id):
            vote_effect = 1
        elif in_sorted_list(user_details['downvoted_reply_ids'], reply.id):
            vote_effect = -1
        reply_json = reply_view(reply=reply, variant=3, user_id=user_id,
            is_user_banned_from_community=reply.community_id in user_details['user_ban_community_ids'],
            is_user_following_community=in_sorted_list(user_details['followed_community_ids'], reply.community_id),
            is_reply_bookmarked=reply.id in user_details['bookmarked_reply_ids'],
            is_creator_blocked=in_sorted_list(user_details['blocked_creator_ids'], reply.user_id),
            vote_effect=vote_effect,
            is_reply_subscribed=reply.id in user_details['subscribed_reply_ids'],
            is_user_moderator=reply.community_id in user_details['moderated_community_ids'])
        reply_json['comment_reply'] = reply_view(reply=reply, variant=6, user_id=user_id, read_comment_ids=read_comment_ids)
        reply_json['recipient'] = recipient
        reply_list.append(reply_json)
    list_json = {
        "replies": reply_list,
        'next_page': str(replies.next_num) if replies.next_num else None
    }

    return list_json


def get_user_media(auth, data):
    page = int(data['page']) if 'page' in data else 1
    limit = int(data['limit']) if 'limit' in data else 50

    if limit > current_app.config["PAGE_LENGTH"]:
        limit = current_app.config["PAGE_LENGTH"]

    try:
        user_id = authorise_api_user(auth)
    except Exception:
        if current_user.is_authenticated:
            user_id = current_user.id
        else:
            raise Exception('incorrect_login')
    files = File.query.join(user_file).filter(user_file.c.user_id == user_id).order_by(-File.id)

    files = files.paginate(page=page, per_page=limit, error_out=False)
    file_list = []
    for file in files:
        file_json = {}
        file_json['name'] = file.file_name or str(furl(file.source_url).path).split('/')[-1]
        file_json['url'] = storefront_link(file.source_url)   # the media library shows it on this storefront
        file_list.append(file_json)

    result_json = {
        'media': file_list,
        'next_page': str(files.next_num) if files.next_num else None
    }
    return result_json


def post_user_mark_all_as_read(auth):
    user = authorise_api_user(auth, return_type='model')

    notifications = Notification.query.filter_by(user_id=user.id, read=False)
    for notification in notifications:
        notification.read = True

    user.unread_notifications = 0

    conversations = Conversation.query.filter_by(read=False).join(ChatMessage,
                                                                  ChatMessage.conversation_id == Conversation.id).filter_by(
        recipient_id=user.id)
    for conversation in conversations:
        conversation.read = True

    chat_messages = ChatMessage.query.filter_by(recipient_id=user.id)
    for chat_message in chat_messages:
        chat_message.read = True

    db.session.commit()

    return {'replies': []}


def put_user_subscribe(auth, data):
    person_id = data['person_id']
    subscribe = data['subscribe']

    user_id = shared_user.subscribe_user(person_id, subscribe, SRC_API, auth)
    user_json = user_view(user=person_id, variant=5, user_id=user_id)
    user_json["subscribed"] = subscribe
    return user_json


def put_user_save_user_settings(auth, data):
    user: User = authorise_api_user(auth, return_type='model')
    show_nsfw = data['show_nsfw'] if 'show_nsfw' in data else None
    nsfw_visibility = data['nsfw_visibility'] if 'nsfw_visibility' in data else None
    show_nsfl = data['show_nsfl'] if 'show_nsfl' in data else None
    nsfl_visibility = data['nsfl_visibility'] if 'nsfl_visibility' in data else None
    show_genai = data['show_genai'] if 'show_genai' in data else None
    genai_visibility = data['genai_visibility'] if 'genai_visibility' in data else None
    show_read_posts = data['show_read_posts'] if 'show_read_posts' in data else None
    about = data['bio'] if 'bio' in data else None
    # D1186. These read `default_sort_type` and tested for `default_sort` --
    # two different keys. The schema declares `default_sort_type` and
    # marshmallow passes only declared fields, so the test could never be
    # true: BOTH settings were unchangeable through the API, silently.
    # Measured:
    #
    #     PROBE bh1 outcome: accepted | default_sort now: 'hot'   (asked for 'New')
    #     PROBE bh2 outcome: KeyError: 'default_sort_type'        (sending the tested key)
    default_sort = data['default_sort_type'] if 'default_sort_type' in data else None
    default_comment_sort = data['default_comment_sort_type'] if 'default_comment_sort_type' in data else None
    extra_fields = data['extra_fields'] if 'extra_fields' in data else None
    reply_collapse_threshold = data['reply_collapse_threshold'] if 'reply_collapse_threshold' in data else None
    reply_hide_threshold = data['reply_hide_threshold'] if 'reply_hide_threshold' in data else None
    hide_low_quality = data['hide_low_quality'] if 'hide_low_quality' in data else None
    community_keyword_filter = data['community_keyword_filter'] if 'community_keyword_filter' in data else []
    bot_visibility = data['bot_visibility'] if 'bot_visibility' in data else None
    reposter_visibility = data['reposter_visibility'] if 'reposter_visibility' in data else None
    accept_private_messages = data['accept_private_messages'] if 'accept_private_messages' in data else None
    newsletter = data['newsletter'] if 'newsletter' in data else None
    email_unread = data['email_unread'] if 'email_unread' in data else None
    searchable = data['searchable'] if 'searchable' in data else None
    indexable = data['indexable'] if 'indexable' in data else None
    federate_votes = data['federate_votes'] if 'federate_votes' in data else None
    feed_auto_follow = data['feed_auto_follow'] if 'feed_auto_follow' in data else None
    feed_auto_leave = data['feed_auto_leave'] if 'feed_auto_leave' in data else None
    bot = data['bot'] if 'bot' in data else None
    display_name = data['display_name'] if 'display_name' in data else False

    # D1405. The comment below used to read "valid url passed", and nothing checked
    # that: the schema field is `fields.String` with `metadata={"format": "url"}`, and
    # marshmallow does not validate `metadata`. The string became `File.source_url`,
    # which `User.avatar_image()` and `cover_image()` return unchanged when there is no
    # local copy, and eight templates put those in a bare `href` -- so any authenticated
    # user could give themselves an avatar of `javascript:...` and have it clicked on
    # their own profile page by anyone who visited it.
    #
    # Refused rather than dropped, unlike the federated path: this value came from a
    # caller who is waiting for an answer and can fix it, where a peer's document is
    # ingested as much as it can be. http(s) is the rule because make_image_sizes
    # FETCHES this url with httpx.
    if "avatar" in data:
        if not data["avatar"]:
            # null value passed, remove avatar image
            avatar = None
            remove_avatar = True
        else:
            avatar = _as_url(link_on(data["avatar"], owner_base(user)), 1024)   # the account's domain (C3)
            if avatar is None:
                raise Exception('avatar must be an http:// or https:// url')
            remove_avatar = False
    else:
        avatar = None
        remove_avatar = False

    if "cover" in data:
        if not data["cover"]:
            # null value passed, remove avatar image
            cover = None
            remove_cover = True
        else:
            cover = _as_url(link_on(data["cover"], owner_base(user)), 1024)
            if cover is None:
                raise Exception('cover must be an http:// or https:// url')
            remove_cover = False
    else:
        cover = None
        remove_cover = False

    if 'matrix_user_id' in data:
        if not data['matrix_user_id'] or not data['matrix_user_id'].strip():
            # null (or blank) value passed, remove matrix id
            matrix_user_id = None
            remove_matrix = True
        else:
            # Set to new given value, held to the web settings form's rule (app/user/forms.py validate_matrixuserid)
            matrix_user_id = data['matrix_user_id'].strip()
            if not matrix_user_id.startswith('@'):
                raise Exception('Matrix user ids start with @')
            remove_matrix = False
    else:
        matrix_user_id = None
        remove_matrix = False

    if nsfw_visibility:
        if nsfw_visibility == "Show":
            user.hide_nsfw = 0
        elif nsfw_visibility == "Hide":
            user.hide_nsfw = 1
        elif nsfw_visibility == "Blur":
            user.hide_nsfw = 2
        elif nsfw_visibility == "Transparent":
            user.hide_nsfw = 3
    else:
        if show_nsfw == True:
                user.hide_nsfw = 0
        elif show_nsfw == False:
            user.hide_nsfw = 1
    
    if nsfl_visibility:
        if nsfl_visibility == "Show":
            user.hide_nsfl = 0
        elif nsfl_visibility == "Hide":
            user.hide_nsfl = 1
        elif nsfl_visibility == "Blur":
            user.hide_nsfl = 2
        elif nsfl_visibility == "Transparent":
            user.hide_nsfl = 3
    else:
        if show_nsfl == True:
            user.hide_nsfl = 0
        elif show_nsfl == False:
            user.hide_nsfl = 1

    if genai_visibility:
        if genai_visibility == "Show":
            user.hide_gen_ai = 0
        elif genai_visibility == "Hide":
            user.hide_gen_ai = 1
        elif genai_visibility == "Label":
            user.hide_gen_ai = 2
        elif genai_visibility == "Transparent":
            user.hide_gen_ai = 3
    else:
        if show_genai == True:
            user.hide_gen_ai = 0
        elif show_genai == False:
            user.hide_gen_ai = 1

    if user_in_restricted_country(user):
        user.hide_nsfw = 1  # Hide nsfw
        user.hide_nsfl = 1
    
    if bot_visibility:
        if bot_visibility == "Show":
            user.ignore_bots = 0
        elif bot_visibility == "Hide":
            user.ignore_bots = 1
        elif bot_visibility == "Blur":
            user.ignore_bots = 2
        elif bot_visibility == "Transparent":
            user.ignore_bots = 3

    if reposter_visibility:
        if reposter_visibility == "Show":
            user.ignore_reposters = 0
        elif reposter_visibility == "Hide":
            user.ignore_reposters = 1
        elif reposter_visibility == "Blur":
            user.ignore_reposters = 2
        elif reposter_visibility == "Transparent":
            user.ignore_reposters = 3

    if show_read_posts == True:
        user.hide_read_posts = False
    elif show_read_posts == False:
        user.hide_read_posts = True

    if isinstance(about, str):
        user.about = about = canonicalise_text(about, owner_base(user))   # the account's federating base (C3)
        user.about_html = markdown_to_html(about, link_base=owner_base(user))

    if avatar:
        if user.avatar_id:
            remove_file = db.session.get(File, user.avatar_id)
            if remove_file:
                remove_file.delete_from_disk()
            user.avatar_id = None
        file = File(source_url=avatar)
        db.session.add(file)
        db.session.commit()
        user.avatar_id = file.id
        make_image_sizes(user.avatar_id, 40, 250, 'users')
    elif remove_avatar:
        if user.avatar_id:
            remove_file = db.session.get(File, user.avatar_id)
            if remove_file:
                remove_file.delete_from_disk()
            user.avatar_id = None
        db.session.commit()

    if cover:
        if user.cover_id:
            remove_file = db.session.get(File, user.cover_id)
            if remove_file:
                remove_file.delete_from_disk()
            user.cover_id = None
        file = File(source_url=cover)
        db.session.add(file)
        db.session.commit()
        user.cover_id = file.id
        make_image_sizes(user.cover_id, 700, 1600, 'users')
        cache.delete_memoized(User.cover_image, user)
    elif remove_cover:
        if user.cover_id:
            remove_file = db.session.get(File, user.cover_id)
            if remove_file:
                remove_file.delete_from_disk()
            user.cover_id = None
        db.session.commit()
        cache.delete_memoized(User.cover_image, user)

    if matrix_user_id:
        user.matrix_user_id = matrix_user_id
    elif remove_matrix:
        user.matrix_user_id = ""

    if default_sort is not None:
        user.default_sort = default_sort.lower()
    if default_comment_sort is not None:
        user.default_comment_sort = default_comment_sort.lower()
    
    if extra_fields:
        current_num_fields = user.extra_fields.count()
        new_extra_fields = []
        fields_to_remove = []

        if current_num_fields > 0:
            user_field_ids = [field.id for field in user.extra_fields]
        else:
            user_field_ids = []

        for field in extra_fields:
            if 'id' in field:
                # Editing or deleting existing field
                if field['id'] not in user_field_ids:
                    raise Exception(f"Permission denied. Extra field {field['id']} belongs to different user")
                
                user_field = db.session.get(UserExtraField, field['id'])
                label = field['label'] if 'label' in field else None
                text = field['text'] if 'text' in field else None
                
                if not label or not text:
                    # Mark field for deletion
                    fields_to_remove.append(user_field)
                    current_num_fields -= 1
                else:
                    # Edit existing field; a changed value is checked again before it shows as verified (P4)
                    if user_field.text != text:
                        user_field.verified_at = None
                        user_field.checked_at = None
                    user_field.label = label
                    user_field.text = text
            
            elif 'label' in field and 'text' in field:
                # Create new field
                label = field['label']
                text = field['text']

                if label and text:
                    new_extra_fields.append(UserExtraField(label=label.strip(), text=text.strip()))
                    current_num_fields += 1
            
        if current_num_fields <= 4:
            # Remove fields
            for field in fields_to_remove:
                db.session.delete(field)
            # Add new fields
            for field in new_extra_fields:
                user.extra_fields.append(field)
        elif current_num_fields > 4:
            raise Exception("Cannot have more than four extra fields")
    
    if reply_collapse_threshold:
        user.reply_collapse_threshold = reply_collapse_threshold
    
    if reply_hide_threshold:
        user.reply_hide_threshold = reply_hide_threshold
    
    if hide_low_quality == True:
        user.hide_low_quality = True
    elif hide_low_quality == False:
        user.hide_low_quality = False
    
    if community_keyword_filter:
        user.community_keyword_filter = ", ".join(community_keyword_filter)
    elif community_keyword_filter is None:
        user.community_keyword_filter = ""
    
    if accept_private_messages:
        if accept_private_messages == "None":
            user.accept_private_messages = 0
        elif accept_private_messages == "Local":
            user.accept_private_messages = 1
        elif accept_private_messages == "Trusted":
            user.accept_private_messages = 2
        elif accept_private_messages == "All":
            user.accept_private_messages = 3
    
    if newsletter == True:
        user.newsletter = True
    elif newsletter == False:
        user.newsletter = False
    
    if email_unread == True:
        user.email_unread = True
    elif email_unread == False:
        user.email_unread = False
    
    if searchable == True:
        user.searchable = True
    elif searchable == False:
        user.searchable = False
    
    if indexable == True:
        user.indexable = True
    elif indexable == False:
        user.indexable = False
    
    if federate_votes == True:
        user.vote_privately = False
    elif federate_votes == False:
        user.vote_privately = True
    
    if feed_auto_follow == True:
        user.feed_auto_follow = True
    elif feed_auto_follow == False:
        user.feed_auto_follow = False
    
    if feed_auto_leave == True:
        user.feed_auto_leave = True
    elif feed_auto_leave == False:
        user.feed_auto_leave = False
    
    if bot == True:
        user.bot = True
    elif bot == False:
        user.bot = False
    
    if display_name == "[deleted]":
        raise Exception("this display name is reserved")
    elif display_name:
        user.title = display_name
    elif display_name is None:
        user.title = None
    stamp_activity(user)
    # save the change to the db
    db.session.commit()
    if any(key in data for key in PROFILE_KEYS):   # modern UI P4: what the actor document carries changed
        federate_profile(user)

    cache.delete_memoized(user_view)

    user_json = {"my_user": user_view(user=user, variant=6)}
    return user_json


def get_user_notifications(auth, data):
    # get the user from data.user_id
    user = authorise_api_user(auth, return_type='model')

    # get the status from data.status
    status = data['status']

    # get the page for pagination from the data.page
    page = int(data['page']) if 'page' in data else 1
    limit = int(data['limit']) if 'limit' in data else 10

    if limit > current_app.config["PAGE_LENGTH"]:
        limit = current_app.config["PAGE_LENGTH"]

    # currently supported notif types
    supported_notif_types = [
        NOTIF_USER,
        NOTIF_COMMUNITY,
        NOTIF_TOPIC,
        NOTIF_POST,
        NOTIF_REPLY,
        NOTIF_FEED,
        NOTIF_MENTION,
        NOTIF_MODERATION
    ]

    # every filter is in the query, so a page is full and the next one starts where it ended
    user_notifications = Notification.query.filter(Notification.user_id == user.id,
                                                   Notification.notif_type.in_(supported_notif_types),
                                                   Notification.subtype != None)
    if status == 'Read':
        user_notifications = user_notifications.filter(Notification.read == True)
    elif status in ('Unread', 'New'):
        user_notifications = user_notifications.filter(Notification.read == False)
    elif status != 'All':
        user_notifications = user_notifications.filter(false())   # a status this API does not name lists nothing
    user_notifications = user_notifications.order_by(desc(Notification.created_at)).\
        paginate(page=page, per_page=limit, error_out=False)

    # none about something hidden here: its row would name it (follow-up F6)
    on_page = list(user_notifications)
    shown = [item for item, hidden in zip(on_page, hidden_notifications(on_page)) if not hidden]   # a query per model

    items = []
    for item in shown:
        try:
            items.append(_process_notification_item(item))
        except AttributeError:
            # Something couldn't be fetched from the db, just skip
            continue

    # get counts for new/read/all
    counts = {}
    counts['total'] = Notification.query.with_entities(func.count()).where(Notification.user_id == user.id).scalar()
    counts['unread'] = Notification.query.with_entities(func.count()).where(Notification.user_id == user.id).where(Notification.read == False).scalar()
    hidden = hidden_by_read_state(user.id)   # those the list leaves out count nowhere, read or not (F6, m1)
    counts['total'] -= hidden[True] + hidden[False]
    counts['unread'] -= hidden[False]
    counts['read'] = counts['total'] - counts['unread']

    # make dicts of that and pass back
    res = {}
    res['username'] = user.user_name
    res['status'] = status
    res['counts'] = counts
    res['items'] = items
    res['next_page'] = str(user_notifications.next_num) if user_notifications.next_num is not None else None
    return res


def _process_notification_item(item):
    # for the NOTIF_USER
    if item.notif_type == NOTIF_USER:
        author = db.session.get(User, item.author_id)
        post = db.session.get(Post, item.targets['post_id'])
        notification_json = {}
        notification_json['notif_id'] = item.id
        notification_json['notif_type'] = NOTIF_USER
        notification_json['notif_subtype'] = item.subtype
        notification_json['author'] = user_view(user=author.id, variant=1, user_id=item.user_id)
        notification_json['post'] = post_view(post, variant=2, user_id=item.user_id)
        notification_json['post_id'] = post.id
        notification_json['notif_body'] = post.body if post.body else ''
        notification_json['status'] = 'Read' if item.read else 'Unread'
        return notification_json
    elif item.notif_type == NOTIF_MODERATION:
        # The moderator is not named (spec 2026-11-03-rbac-design.md, follow-up 3): the required `author` is the
        # content's, the recipient
        notification_json = {'notif_id': item.id, 'notif_type': NOTIF_MODERATION, 'notif_subtype': item.subtype,
                             'author': user_view(user=item.user_id, variant=1, user_id=item.user_id),
                             'notif_body': item.title, 'reason': item.targets.get('reason') or '',
                             'post_id': item.targets['post_id'],
                             'status': 'Read' if item.read else 'Unread'}
        if 'comment_id' in item.targets:
            notification_json['comment_id'] = item.targets['comment_id']
        return notification_json
    # for the NOTIF_COMMUNITY
    elif item.notif_type == NOTIF_COMMUNITY:
        author = db.session.get(User, item.author_id)
        post = db.session.get(Post, item.targets['post_id'])
        community = db.session.get(Community, item.targets['community_id'])
        notification_json = {}
        notification_json['notif_id'] = item.id
        notification_json['notif_type'] = NOTIF_COMMUNITY
        notification_json['notif_subtype'] = item.subtype
        notification_json['author'] = user_view(user=author.id, variant=1, user_id=item.user_id)
        notification_json['post'] = post_view(post, variant=2, user_id=item.user_id)
        notification_json['post_id'] = post.id
        notification_json['community'] = community_view(community, variant=1)
        notification_json['notif_body'] = post.body if post.body else ''
        notification_json['status'] = 'Read' if item.read else 'Unread'
        return notification_json
    # for the NOTIF_TOPIC
    elif item.notif_type == NOTIF_TOPIC:
        author = db.session.get(User, item.author_id)
        post = db.session.get(Post, item.targets['post_id'])
        notification_json = {}
        notification_json['notif_id'] = item.id
        notification_json['notif_type'] = NOTIF_TOPIC
        notification_json['notif_subtype'] = item.subtype
        notification_json['author'] = user_view(user=author.id, variant=1, user_id=item.user_id)
        notification_json['post'] = post_view(post, variant=2, user_id=item.user_id)
        notification_json['post_id'] = post.id
        notification_json['notif_body'] = post.body if post.body else ''
        notification_json['status'] = 'Read' if item.read else 'Unread'
        return notification_json
    # for the NOTIF_POST
    elif item.notif_type == NOTIF_POST:
        author = db.session.get(User, item.author_id)
        post = db.session.get(Post, item.targets['post_id'])
        comment = db.session.get(PostReply, item.targets['comment_id'])
        notification_json = {}
        notification_json['notif_id'] = item.id
        notification_json['notif_type'] = NOTIF_POST
        notification_json['notif_subtype'] = item.subtype
        notification_json['author'] = user_view(user=author.id, variant=1, user_id=item.user_id)
        notification_json['post'] = post_view(post, variant=2, user_id=item.user_id)
        notification_json['post_id'] = post.id
        notification_json['comment'] = reply_view(comment, variant=1)
        notification_json['comment_id'] = comment.id
        notification_json['notif_body'] = comment.body if comment.body else ''
        notification_json['status'] = 'Read' if item.read else 'Unread'
        return notification_json
    # for the NOTIF_REPLY
    elif item.notif_type == NOTIF_REPLY:
        author = db.session.get(User, item.author_id)
        post = db.session.get(Post, item.targets['post_id'])
        comment = db.session.get(PostReply, item.targets['comment_id'])
        notification_json = {}
        notification_json['notif_id'] = item.id
        notification_json['notif_type'] = NOTIF_REPLY
        notification_json['notif_subtype'] = item.subtype
        notification_json['author'] = user_view(user=author.id, variant=1, user_id=item.user_id)
        notification_json['post'] = post_view(post, variant=2, user_id=item.user_id)
        notification_json['post_id'] = post.id
        notification_json['comment'] = reply_view(comment, variant=1)
        notification_json['comment_view'] = reply_view(comment, variant=3, user_id=item.user_id)
        notification_json['comment_id'] = comment.id
        notification_json['notif_body'] = comment.body if comment.body else ''
        notification_json['status'] = 'Read' if item.read else 'Unread'
        return notification_json
    # for the NOTIF_FEED
    elif item.notif_type == NOTIF_FEED:
        author = db.session.get(User, item.author_id)
        post = db.session.get(Post, item.targets['post_id'])
        notification_json = {}
        notification_json['notif_id'] = item.id
        notification_json['notif_type'] = NOTIF_FEED
        notification_json['notif_subtype'] = item.subtype
        notification_json['author'] = user_view(user=author.id, variant=1, user_id=item.user_id)
        notification_json['post'] = post_view(post, variant=2, user_id=item.user_id)
        notification_json['post_id'] = post.id
        notification_json['notif_body'] = post.body if post.body else ''
        notification_json['status'] = 'Read' if item.read else 'Unread'
        return notification_json
    # for the NOTIF_MENTION
    elif item.notif_type == NOTIF_MENTION:
        notification_json = {}
        if item.subtype == 'post_mention':
            author = db.session.get(User, item.author_id)
            post = db.session.get(Post, item.targets['post_id'])
            notification_json['author'] = user_view(user=author.id, variant=1, user_id=item.user_id)
            notification_json['post'] = post_view(post, variant=2, user_id=item.user_id)
            notification_json['post_id'] = post.id
            notification_json['notif_id'] = item.id
            notification_json['notif_type'] = NOTIF_MENTION
            notification_json['notif_subtype'] = item.subtype
            notification_json['notif_body'] = post.body if post.body else ''
            notification_json['status'] = 'Read' if item.read else 'Unread'
            return notification_json
        if item.subtype == 'comment_mention':
            author = db.session.get(User, item.author_id)
            comment = db.session.get(PostReply, item.targets['comment_id'])
            notification_json['author'] = user_view(user=author.id, variant=1, user_id=item.user_id)
            notification_json['comment'] = reply_view(comment, variant=1)
            notification_json['comment_id'] = comment.id
            notification_json['notif_id'] = item.id
            notification_json['notif_type'] = NOTIF_MENTION
            notification_json['notif_subtype'] = item.subtype
            notification_json['notif_body'] = comment.body if comment.body else ''
            notification_json['status'] = 'Read' if item.read else 'Unread'
            return notification_json
    
    return False


def put_user_notification_state(auth, data):
    user_id = authorise_api_user(auth)
    notif_id = data['notif_id']
    read_state = data['read_state']

    # get the notification from the data.notif_id
    notif = Notification.query.filter_by(id=notif_id, user_id=user_id).one()
    if notification_hidden(notif):   # about a row hidden here: answered as one nobody holds, before any write (F6, R1)
        raise NoResultFound('No row was found when one was required')

    try:
        # make a json for the specific notification and return that one item
        res = _process_notification_item(notif)
    except AttributeError:
        # Problems looking something up in the db
        raise Exception("There was a problem processing that notification")
    
    if not res:
        # Unsupported notification type
        raise Exception("This notification type is currently unsupported in the api")

    # set the read state for the notification
    notif.read = read_state

    # commit that change to the db
    db.session.commit()

    # D1187. `_process_notification_item` builds `status` from `item.read`,
    # and it runs ABOVE the write -- so marking a notification read answered
    # `'Unread'`, contradicting the change it had just made. Measured: `PROBE
    # bh4 answered status: 'Unread' | stored read: True`. The view is built
    # first on purpose: it is what validates the notification is one this
    # endpoint can represent, and nothing should be written if it is not.
    res['status'] = 'Read' if read_state else 'Unread'

    return res


def get_user_notifications_count(auth):
    # get the user
    user = authorise_api_user(auth, return_type='model')
    # get the user's unread notifications count
    unread_notifs_count = Notification.query.with_entities(func.count()).where(Notification.user_id == user.id).\
        where(Notification.read == False).scalar()
    unread_notifs_count -= sum(hidden_unread(user.id).values())   # those hidden here count nowhere (F6, m1)
    # make the dict and add that info, then return it
    res = {}
    res['count'] = unread_notifs_count
    return res


def put_user_mark_all_notifications_read(auth):
    # get the user
    user = authorise_api_user(auth, return_type='model')
    # set all the user's notifs as read
    db.session.execute(text('UPDATE notification SET read=true WHERE user_id = :user_id'), {'user_id': user.id})
    # D1188. The rows were updated and `user.unread_notifications` was not --
    # and that column is what `get_user_unread_count` answers with, so the
    # badge kept its number after "mark all as read". Measured: `PROBE bh5
    # counter column: 1 | counted unread: {'count': 0}`.
    # `post_user_mark_all_as_read`, the same intent one endpoint away, zeroes
    # it: fact 478 again.
    user.unread_notifications = 0
    # save the changes to the db
    db.session.commit()
    # return a message, though it may not be used by the client
    res = {"mark_all_notifications_as_read": "complete"}
    return res


def post_user_verify_credentials(data):
    username = data['username'].lower()
    password = data['password']

    # The web login's finder: a bare name on the storefront's domain, a handle on the hosted domain it names, an
    # email anywhere. A handle on a domain this site does not host finds nobody, and fails as a wrong password does
    user = auth_util.find_user(username)

    # D1179. The API's own login (`api_log_user_in`) refuses a
    # banned account with `incorrect_login`; this endpoint answered 200 for
    # one. A client that asks here whether a password is good was told yes for
    # an account that cannot log in -- and the pair of answers distinguished a
    # banned account from a wrong password, which is the account-state oracle
    # D1131 closed on the web arm. Measured: `PROBE bf6 outcome: accepted`.
    # `is_ban_exempt()` matches the login's own carve-out for whoever set the
    # instance up.
    # Onion only (spec 3.7): a password check like /user/login, counted on the same counters (OnionLoginGate)
    gate = onion_login_gate(username, user)
    if gate.wait:
        api_abort(429, message=str(onion_wait_message(gate.wait)))

    # An account in hidden backoff is verified all the same and refused: a wrong password's answer and cost. So is a
    # name with no account, against a dummy hash, or the time taken tells which names have accounts.
    if user is None:
        verify_password_hash(dummy_password_hash(), password)
    if user is None or not user.check_password(password, refuse=gate.hidden):
        log_login_failure()
        raise BlockingIOError
    if not user.is_ban_exempt() and user.banned:
        raise BlockingIOError
    # The login's rule on the second factor, its bucket of codes included: without it this check told anyone whether
    # a two-factor account's password was right (owner ruling 2026-11-30)
    second_factor = shared_auth.second_factor_refusal(user, data.get('totp_2fa_token'))
    if second_factor is not None:
        raise Exception(second_factor)

    onion_login_succeeded(username, user)
    return {}


def post_user_set_flair(auth, data):
    flair_text = data['flair_text'] if 'flair_text' in data else None

    if flair_text is not None and len(flair_text) > 50:
        raise Exception('Flair text is too long (50 chars max)')

    user = authorise_api_user(auth, return_type='model')
    community_id = data['community_id']

    # D1175. `community_id` is whatever the caller sent, and the INSERT below
    # carries it into `user_flair.community_id`, which is a foreign key:
    # `psycopg2.errors.ForeignKeyViolation ... user_flair_community_id_fkey`,
    # measured as PROBE bf1.
    a_community(community_id)   # hidden here or nobody's: one answer (follow-up F6)

    try:
        if flair_text is not None:
            user_flair = UserFlair.query.filter_by(user_id=user.id, community_id=community_id).one()
            user_flair.flair = flair_text
            db.session.commit()
        else:
            user_flair = UserFlair.query.filter_by(user_id=user.id, community_id=community_id).one()
            db.session.delete(user_flair)
            db.session.commit()
    except NoResultFound:
        if flair_text is not None:
            user_flair = UserFlair(user_id=user.id, community_id=community_id, flair=flair_text)
            db.session.add(user_flair)
            db.session.commit()

    return user_view(user=user, variant=5, flair_community_id=community_id)


def post_user_follow(auth, data):
    to_follow = data['user_id']

    shared_user.follow_user(to_follow, SRC_API, auth)

    return {'ok': 'ok'}


def post_user_unfollow(auth, data):
    unfollow_id = data['user_id']

    shared_user.unfollow_user(unfollow_id, SRC_API, auth)

    return {'ok': 'ok'}


def post_user_set_note(auth, data):
    user = authorise_api_user(auth, return_type='model')
    target_user_id = data["person_id"]
    note_text = data["note"] if "note" in data else None

    # D1176. `user_note.target_id` is a foreign key and `person_id` is
    # whatever the caller sent: `psycopg2.errors.ForeignKeyViolation ...
    # user_note_target_id_fkey`, measured as PROBE bf3.
    a_person(target_user_id)   # hidden here or nobody's: one answer (follow-up F6)

    if note_text:
        note_text = note_text.strip()
        existing_note = UserNote.query.filter(UserNote.target_id == target_user_id, UserNote.user_id == user.id).first()
        if existing_note:
            existing_note.body = note_text
        else:
            usernote = UserNote(target_id=target_user_id, user_id=user.id, body=note_text)
            db.session.add(usernote)
    else:
        existing_note = UserNote.query.filter(UserNote.target_id == target_user_id, UserNote.user_id == user.id).first()
        if existing_note:
            db.session.delete(existing_note)
    
    db.session.commit()

    cache.delete_memoized(user_view)
    cache.delete_memoized(user_notes, user.id)

    return user_view(user=target_user_id, variant=5, user_id=user.id)


def post_user_ban(auth, data):
    user = authorise_api_user(auth, return_type='model')
    target_user_id = data["person_id"]
    ban_ip_address = data['ban_ip_address'] if 'ban_ip_address' in data else False
    purge_content = data['purge_content'] if 'purge_content' in data else False
    reason = data['reason'] if 'reason' in data else ''
    expires_at = None
    if isinstance(data.get('expires_at', None), str):
        expires_at = a_ban_expiry(data['expires_at'])
        if expires_at < utcnow():
            raise Exception("expires_at must be a time in the future. - "
                            f"Current time: {utc_z(utcnow(), 'microseconds')} - "
                            f"Time provided: {utc_z(expires_at, 'microseconds')}")

    # D1177. `ban_user` does `db.session.get(User, person_id)` and then
    # `to_ban.banned = True`, so an id that does not resolve was
    # `AttributeError: 'NoneType' object has no attribute 'banned'`.
    # Measured as PROBE bf5.
    target = a_person(target_user_id)   # hidden here or nobody's: one answer (follow-up F6)
    # the profile's ban page's rule (D1178: only an admin bans an admin, nobody user 1; RB6: a holder scoped to a
    # domain bans nobody holding a role)
    refusal = ban_refusal(user, target)
    if refusal != 'forbidden':
        if refusal is not None:
            raise Exception('cannot_ban_self' if refusal == 'cannot_ban_self' else 'cannot_ban_admin')

        shared_user.ban_user({'person_id': target_user_id,
                  'ban_ip_address': ban_ip_address,
                  'purge_content': purge_content,
                  'reason': reason,
                  'expires_at': expires_at}, SRC_API, auth)
    else:
        abort(403)

    return user_view(user=target_user_id, variant=5, user_id=user.id)


def post_user_unban(auth, data):
    user = authorise_api_user(auth, return_type='model')
    target_user_id = data["person_id"]

    target = a_person(target_user_id)  # D1177's twin; hidden here or nobody's: one answer (follow-up F6)
    refusal = unban_refusal(user, target)   # the profile's unban's rule: 'ban users', not 'manage users' alone
    if refusal != 'forbidden':
        if refusal is not None:
            raise Exception(refusal)

        shared_user.unban_user({'person_id': target_user_id}, SRC_API, auth)
    else:
        abort(403)

    return user_view(user=target_user_id, variant=5, user_id=user.id)


def post_user_logout(auth):
    """Revoke the current JWT token by adding its jti to RevokedToken table."""
    if not auth:
        raise Exception('incorrect_login')
    
    token = bearer_credentials(auth)
    if token is None:
        raise Exception('incorrect_login')
    
    try:
        decoded = jwt.decode(token, current_app.config['SECRET_KEY'], algorithms=["HS256"])
    except Exception:
        raise Exception('incorrect_login')
    
    jti = decoded.get('jti')
    if not jti:
        # D1182: a token with no jti cannot be revoked, so logout must not claim it was. encode_jwt_token always
        # mints one; nothing this instance issues for login lacks it.
        raise Exception('incorrect_login')
    # Check if already revoked
    if not RevokedToken.query.filter_by(jti=jti).first():
        revoked_token = RevokedToken(jti=jti)
        db.session.add(revoked_token)
        db.session.commit()
    
    return {'success': True}


def post_user_register(data):
    return auth_util.register_from_api(data)


def get_user_captcha():
    """Lemmy's get_captcha: `ok` is null when the instance asks for no captcha, else the base64 image and audio (no
    data: prefix) and the uuid that register's captcha_uuid names. The image is a JPEG, in Lemmy's `png` key."""
    if is_onion_request():
        raise Exception('registration_closed')   # the onion takes no app signups (AR3), so it hands out no captchas
    if not captcha_enabled():
        return {'ok': None}
    captcha = create_captcha()
    def strip(data_uri):
        return data_uri.split(',', 1)[1].replace('\n', '')
    return {'ok': {'png': strip(captcha['image']), 'wav': strip(captcha['audio']), 'uuid': captcha['uuid']}}


def _page_and_limit(data) -> tuple[int, int]:
    """`page` and `limit` of a paged list: at most PAGE_LENGTH rows a page, as the other alpha lists clamp them."""
    page = data["page"] if "page" in data else 1
    limit = data["limit"] if "limit" in data else 20
    return page, min(limit, current_app.config["PAGE_LENGTH"])


def get_user_activity_alerts(auth, data):
    type_ = data["type_"] if "type_" in data else "Posts"
    filter = data["filter"] if "filter" in data else "All"
    sort = data["sort"] if "sort" in data else "New"
    page, limit = _page_and_limit(data)

    user_id = authorise_api_user(auth)

    if type_ == "Posts":
        if filter == 'Mine':
            entities = Post.query.filter_by(deleted=False, user_id=user_id). \
                join(NotificationSubscription, NotificationSubscription.entity_id == Post.id). \
                filter_by(type=NOTIF_POST, user_id=user_id)

        elif filter == 'Others':
            entities = Post.query.filter(Post.deleted == False, Post.status > POST_STATUS_REVIEWING,
                                         Post.user_id != user_id). \
                join(NotificationSubscription, NotificationSubscription.entity_id == Post.id). \
                filter_by(type=NOTIF_POST, user_id=user_id)

        else:  # default to 'All' filter
            entities = Post.query.filter_by(deleted=False). \
                join(NotificationSubscription, NotificationSubscription.entity_id == Post.id). \
                filter_by(type=NOTIF_POST, user_id=user_id)
        # never a post the caller may no longer see, nor one hidden on this storefront (follow-up F6)
        entities = without_hidden_here(entities.filter(visible_to_clause(Post, user_id)), Post, True)

    elif type_ == "Users":
        entities = User.query.filter_by(deleted=False). \
            join(NotificationSubscription, NotificationSubscription.entity_id == User.id). \
            filter_by(type=NOTIF_USER, user_id=user_id)
        entities = without_hidden_here(entities, User, True)

    elif type_ == "Topics":
        entities = Topic.query.join(NotificationSubscription, NotificationSubscription.entity_id == Topic.id). \
            filter_by(type=NOTIF_TOPIC, user_id=user_id)

    elif type_ == "Feeds":
        entities = Feed.query.join(NotificationSubscription, NotificationSubscription.entity_id == Feed.id). \
            filter_by(type=NOTIF_FEED, user_id=user_id)
        entities = without_hidden_here(entities, Feed, True)

    elif type_ == "Communities":
        if filter == 'Mine':
            entities = Community.query. \
                join(CommunityMember, CommunityMember.community_id == Community.id). \
                filter_by(user_id=user_id, is_moderator=True). \
                join(NotificationSubscription, NotificationSubscription.entity_id == CommunityMember.community_id). \
                filter_by(type=NOTIF_COMMUNITY, user_id=user_id)

        elif filter == 'Others':
            entities = Community.query. \
                join(CommunityMember, CommunityMember.community_id == Community.id). \
                filter_by(user_id=user_id, is_moderator=False). \
                join(NotificationSubscription, NotificationSubscription.entity_id == CommunityMember.community_id). \
                filter_by(type=NOTIF_COMMUNITY, user_id=user_id)

        else:  # default to 'all' filter
            entities = Community.query. \
                join(NotificationSubscription, NotificationSubscription.entity_id == Community.id). \
                filter_by(type=NOTIF_COMMUNITY, user_id=user_id)
        entities = without_hidden_here(entities, Community, True)

    else:  # "Comments": the schema allows no other type_
        if filter == 'Mine':
            entities = PostReply.query.filter_by(deleted=False, user_id=user_id). \
                join(NotificationSubscription, NotificationSubscription.entity_id == PostReply.id). \
                filter_by(type=NOTIF_REPLY, user_id=user_id)

        elif filter == 'Others':
            entities = PostReply.query.filter(PostReply.deleted == False, PostReply.user_id != user_id). \
                join(NotificationSubscription, NotificationSubscription.entity_id == PostReply.id). \
                filter_by(type=NOTIF_REPLY, user_id=user_id)

        else:  # default to 'all' filter
            entities = PostReply.query.filter_by(deleted=False). \
                join(NotificationSubscription, NotificationSubscription.entity_id == PostReply.id). \
                filter_by(type=NOTIF_REPLY, user_id=user_id)
        entities = without_hidden_here(entities.filter(visible_to_clause(PostReply, user_id)), PostReply, True)

    if sort == "Old":
        entities = entities.order_by(asc(NotificationSubscription.created_at))
    else:
        entities = entities.order_by(desc(NotificationSubscription.created_at))

    entities = entities.paginate(page=page, per_page=limit, error_out=False)

    v1 = dict()
    v1["next_page"] = str(entities.next_num) if entities.next_num else None

    if type_ == "Posts":
        v1["posts"] = []
        for post in entities:
            v1["posts"].append(post_view(post=post, variant=2, stub=False, user_id=user_id))
    elif type_ == "Users":
        v1["users"] = []
        for user in entities:
            v1["users"].append(user_view(user=user, user_id=user_id, variant=2, stub=True))
    elif type_ == "Topics":
        # Need to do some extra work for topics
        banned_from = communities_banned_from(user_id)
        communities_moderating = moderating_communities_ids(user_id)
        communities_joined = joined_or_modding_communities(user_id)
        blocked_community_ids = blocked_communities(user_id)
        blocked_instance_ids = blocked_or_banned_instances(user_id)

        v1["topics"] = []
        for topic in entities:
            topic_dict = topic_view(
                topic=topic,
                variant=1,
                banned_from=banned_from,
                communities_joined=communities_joined,
                communities_moderating=communities_moderating,
                blocked_community_ids=blocked_community_ids,
                blocked_instance_ids=blocked_instance_ids,
                include_communities=False,
                user_id=user_id,
                )
            topic_dict["children"] = []  # Do not include children here

            v1["topics"].append(topic_dict)

    elif type_ == "Feeds":
        # Need to do some extra work for feeds
        blocked_community_ids = blocked_communities(user_id)
        blocked_instance_ids = blocked_or_banned_instances(user_id)
        subscribed = subscribed_feeds(user_id)
        banned_from = communities_banned_from(user_id)
        communities_moderating = moderating_communities_ids(user_id)
        communities_joined = joined_or_modding_communities(user_id)

        v1["feeds"] = []
        for feed in entities:
            v1["feeds"].append(feed_view(
                feed=feed,
                variant=2,
                user_id=user_id,
                subscribed=subscribed,
                include_communities=False,
                communities_moderating=communities_moderating,
                banned_from=banned_from,
                communities_joined=communities_joined,
                blocked_community_ids=blocked_community_ids,
                blocked_instance_ids=blocked_instance_ids,
            )["feed"])

    elif type_ == "Communities":
        v1["communities"] = []
        for community in entities:
            v1["communities"].append(community_view(community=community, variant=2, stub=False, user_id=user_id))

    else:
        v1["comments"] = []
        for comment in entities:
            v1["comments"].append(reply_view(reply=comment, variant=3, user_id=user_id))

    return v1


def post_user_activity_alert(auth, data, subscribe = True):
    post_id = data["post_id"] if "post_id" in data else None
    comment_id = data["comment_id"] if "comment_id" in data else None
    person_id = data["person_id"] if "person_id" in data else None
    topic_id = data["topic_id"] if "topic_id" in data else None
    feed_id = data["feed_id"] if "feed_id" in data else None
    community_id = data["community_id"] if "community_id" in data else None

    user_id = authorise_api_user(auth)
    v1 = dict()

    # Each id is looked up as its own subscribe endpoint looks it up before anything is subscribed to: one the caller
    # may not see, or one hidden on this storefront, is answered as one nobody holds (follow-up F6, D19).
    if post_id:
        post_id = a_visible_post(post_id, auth).id
        try:
            shared_post.subscribe_post(post_id, subscribe, SRC_API, auth)
        except Exception as e:
            # Ignore exceptions of adding existing or deleting non-existing subs
            if "A subscription for this post" not in str(e):
                raise

        v1["post"] = post_view(post=post_id, variant=2, stub=False, user_id=user_id)

    if comment_id:
        comment_id = a_visible_reply(comment_id, auth).id
        try:
            shared_reply.subscribe_reply(comment_id, subscribe, SRC_API, auth)
        except Exception as e:
            # Ignore exceptions of adding existing or deleting non-existing subs
            if "A subscription for this comment" not in str(e):
                raise

        v1["comment"] = reply_view(reply=comment_id, variant=3, user_id=user_id)

    if person_id:
        person_id = a_person(person_id).id
        try:
            shared_user.subscribe_user(person_id, subscribe, SRC_API, auth)
        except Exception as e:
            # Ignore exceptions of adding existing or deleting non-existing subs
            if "A subscription for this user" not in str(e):
                raise

        v1["user"] = user_view(user=person_id, user_id=user_id, variant=2, stub=True)

    if topic_id:
        if db.session.get(Topic, topic_id) is None:
            raise Exception('topic not found')
        try:
            shared_topic.subscribe_topic(topic_id, subscribe, SRC_API, auth)
        except Exception as e:
            # Ignore exceptions of adding existing or deleting non-existing subs
            if "A subscription for this topic" not in str(e):
                raise

        # Need to do some extra work for topics
        banned_from = communities_banned_from(user_id)
        communities_moderating = moderating_communities_ids(user_id)
        communities_joined = joined_or_modding_communities(user_id)
        blocked_community_ids = blocked_communities(user_id)
        blocked_instance_ids = blocked_or_banned_instances(user_id)

        topic_dict = topic_view(
            topic=topic_id,
            variant=1,
            banned_from=banned_from,
            communities_joined=communities_joined,
            communities_moderating=communities_moderating,
            blocked_community_ids=blocked_community_ids,
            blocked_instance_ids=blocked_instance_ids,
            include_communities=False,
            user_id=user_id
            )
        topic_dict["children"] = []  # Do not include children here

        v1["topic"] = topic_dict

    if feed_id:
        feed_id = a_feed(feed_id, 'feed_not_found').id
        try:
            shared_feed.subscribe_feed(feed_id, subscribe, SRC_API, auth)
        except Exception as e:
            # Ignore exceptions of adding existing or deleting non-existing subs
            if "A subscription for this feed" not in str(e):
                raise

        # Need to do some extra work for feeds
        blocked_community_ids = blocked_communities(user_id)
        blocked_instance_ids = blocked_or_banned_instances(user_id)
        subscribed = subscribed_feeds(user_id)
        banned_from = communities_banned_from(user_id)
        communities_moderating = moderating_communities_ids(user_id)
        communities_joined = joined_or_modding_communities(user_id)

        v1["feed"] = feed_view(
            feed=feed_id,
            variant=2,
            user_id=user_id,
            subscribed=subscribed,
            include_communities=False,
            communities_moderating=communities_moderating,
            banned_from=banned_from,
            communities_joined=communities_joined,
            blocked_community_ids=blocked_community_ids,
            blocked_instance_ids=blocked_instance_ids,
        )["feed"]

    if community_id:
        community_id = a_community(community_id).id
        try:
            shared_community.subscribe_community(community_id, subscribe, SRC_API, auth)
        except Exception as e:
            # Ignore exceptions of adding existing or deleting non-existing subs
            if "A subscription for this community" not in str(e):
                raise

        v1["community"] = community_view(community=community_id, variant=2, stub=False, user_id=user_id)

    return v1


def post_user_activity_alert_delete(auth, data):
    return post_user_activity_alert(auth, data, subscribe=False)


def get_user_block_list_all(auth, data):
    page, limit = _page_and_limit(data)

    user_id = authorise_api_user(auth)

    # Blocked people and communities, without the ones hidden on this storefront, as the web Filters page lists them
    blocked_users = User.query.filter_by(deleted=False).join(UserBlock, UserBlock.blocked_id == User.id). \
        filter(UserBlock.blocker_id == user_id)
    blocked_users = without_local_only_actors(blocked_users, User, True).order_by(User.user_name)
    blocked_users = blocked_users.paginate(page=page, per_page=limit, error_out=False)
    next_page = str(blocked_users.next_num) if blocked_users.next_num else None

    blocked_communities = Community.query.join(CommunityBlock, CommunityBlock.community_id == Community.id). \
        filter(CommunityBlock.user_id == user_id)
    blocked_communities = without_local_only_actors(blocked_communities, Community, True).order_by(Community.title)
    blocked_communities = blocked_communities.paginate(page=page, per_page=limit, error_out=False)
    if not next_page:
        next_page = str(blocked_communities.next_num) if blocked_communities.next_num else None

    # Blocked domains
    blocked_domains = Domain.query.join(DomainBlock, DomainBlock.domain_id == Domain.id). \
        filter(DomainBlock.user_id == user_id).order_by(Domain.name)
    blocked_domains = blocked_domains.paginate(page=page, per_page=limit, error_out=False)
    if not next_page:
        next_page = str(blocked_domains.next_num) if blocked_domains.next_num else None

    # Blocked instances
    blocked_instances = Instance.query.join(InstanceBlock, InstanceBlock.instance_id == Instance.id). \
        filter(InstanceBlock.user_id == user_id).order_by(Instance.domain)
    blocked_instances = blocked_instances.paginate(page=page, per_page=limit, error_out=False)
    if not next_page:
        next_page = str(blocked_instances.next_num) if blocked_instances.next_num else None

    # Blocked flair
    blocked_flair = CommunityFlair.query.join(CommunityFlairBlock,
                                              CommunityFlairBlock.community_flair_id == CommunityFlair.id). \
                                                filter(CommunityFlairBlock.user_id == user_id). \
                                                    order_by(CommunityFlair.flair)
    blocked_flair = blocked_flair.paginate(page=page, per_page=limit, error_out=False)
    if not next_page:
        next_page = str(blocked_flair.next_num) if blocked_flair.next_num else None

    resp = {"next_page": next_page}

    user_list = []
    community_list = []
    domain_list = []
    instance_list = []
    flair_list = []

    for user in blocked_users:
        user_list.append(user_view(user=user, variant=2, user_id=user_id))
    for comm in blocked_communities:
        community_list.append(community_view(community=comm, variant=2, user_id=user_id))
    for domain in blocked_domains:
        domain_list.append(domain_view(domain=domain, variant=1, user_id=user_id))
    for instance in blocked_instances:
        instance_list.append(instance_view(instance=instance, variant=1))
    for flair in blocked_flair:
        flair_list.append(flair_view(flair=flair))

    resp["users"] = user_list
    resp["communities"] = community_list
    resp["domains"] = domain_list
    resp["instances"] = instance_list
    resp["flair"] = flair_list

    return resp


def _forget_filters(user):
    """Drop the memoized filters of `user`, as the web filter pages do after a change."""
    cache.delete_memoized(user_filters_home, user.id)
    cache.delete_memoized(user_filters_posts, user.id)
    cache.delete_memoized(user_filters_replies, user.id)
    cache.delete_memoized(filtered_out_communities, user)


def _own_filter(filter_id, user_id) -> Filter:
    """The caller's filter `filter_id`. Another account's is refused as one nobody holds, so its id tells nothing."""
    filter = db.session.get(Filter, filter_id)
    if not filter or filter.user_id != user_id:
        raise Exception("filter does not exist")
    return filter


def post_user_filter(auth, data):
    title = data["title"]
    filter_home = data["filter_home"]
    filter_posts = data["filter_posts"]
    filter_replies = data["filter_replies"]
    hide_type = data["hide_type"]
    hide_int = 1
    expire_after = data["expire_after"]
    keywords = data["keywords"]

    user = authorise_api_user(auth, return_type='model')
    user_id = user.id

    if hide_type == "Transparent":
        hide_int = 0

    new_filter = Filter(title=title,
                        filter_home=filter_home,
                        filter_posts=filter_posts,
                        filter_replies=filter_replies,
                        hide_type=hide_int,
                        expire_after=expire_after,
                        keywords=keywords,
                        user_id=user_id)

    db.session.add(new_filter)
    db.session.commit()
    _forget_filters(user)

    return filter_view(new_filter, variant=1)


def put_user_filter(auth, data):
    user = authorise_api_user(auth, return_type='model')
    filter = _own_filter(data["filter_id"], user.id)

    title = data["title"] if "title" in data else filter.title
    filter_home = data["filter_home"] if "filter_home" in data else filter.filter_home
    filter_posts = data["filter_posts"] if "filter_posts" in data else filter.filter_posts
    filter_replies = data["filter_replies"] if "filter_replies" in data else filter.filter_replies
    expire_after = data["expire_after"] if "expire_after" in data else filter.expire_after
    keywords = data["keywords"] if "keywords" in data else filter.keywords

    if "hide_type" in data:
        if data["hide_type"] == "Transparent":
            hide_int = 0
        else:
            hide_int = 1
    else:
        hide_int = filter.hide_type

    filter.title = title
    filter.filter_home = filter_home
    filter.filter_posts = filter_posts
    filter.filter_replies = filter_replies
    filter.expire_after = expire_after
    filter.hide_type = hide_int
    filter.keywords = keywords

    db.session.commit()
    _forget_filters(user)

    return filter_view(filter, variant=1)


def post_user_filter_delete(auth, data):
    user = authorise_api_user(auth, return_type='model')
    filter = _own_filter(data["filter_id"], user.id)

    db.session.delete(filter)
    db.session.commit()
    _forget_filters(user)

    return


def get_user_filter(auth, data):
    user_id = authorise_api_user(auth)
    return filter_view(_own_filter(data["filter_id"], user_id), variant=1)


def get_user_filter_list(auth, data):
    page, limit = _page_and_limit(data)

    user_id = authorise_api_user(auth)

    filters = Filter.query.filter_by(user_id=user_id).order_by(Filter.title)

    filters = filters.paginate(page=page, per_page=limit, error_out=False)
    next_page = str(filters.next_num) if filters.next_num else None

    filter_list = []

    for filter_item in filters:
        filter_list.append(filter_view(filter=filter_item, variant=1))

    resp = dict()
    resp["filters"] = filter_list
    resp["next_page"] = next_page

    return resp
