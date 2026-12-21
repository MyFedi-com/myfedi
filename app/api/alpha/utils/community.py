from datetime import datetime, timezone

from dateutil.relativedelta import relativedelta
from flask import current_app
from sqlalchemy import desc, or_, text, asc
from sqlalchemy.orm.exc import NoResultFound

from app.rfc3339 import utc_z
from app.extensions import db, cache
from app.api.alpha.views import community_view, user_view, post_view, cached_modlist_for_community, flair_view, \
    shown_community_modlist
from app.community.util import search_for_community
from app.constants import *
from app.local_only import found_here, hidden_here, without_local_only_actors
from app.api.alpha.utils.found import a_community, a_post, a_user
from app.activitypub.util import find_microblogging_community
from app.storefront import acting_domain, current_storefront, domain_authority, domain_boost_expr, domain_by_id, on_domain
from app.models import Community, CommunityMember, User, CommunityBan, Notification, CommunityJoinRequest, \
    NotificationSubscription, Post, CommunityFlair, Feed, utcnow
# The module, not the names: app.shared.community reaches this file through a blueprint
# package before they are defined (import cycle: app.shared.community)
import app.shared.community as shared_community
# The module, not the names: app.shared.feed reaches this file through a blueprint
# package before they are defined (import cycle: app.shared.feed)
import app.shared.feed as shared_feed
from app.shared.tasks import task_selector
from app.visibility import can_view
from app.utils import user_banned_from_community, authorise_api_user, communities_banned_from_all_users, moderating_communities_ids, \
    blocked_or_banned_instances
from app.utils import post_labels, record_label_change, communities_banned_from, blocked_instances, blocked_communities, shorten_string, \
    joined_communities, moderating_communities, expand_hex_color, community_membership, subscribed_feeds, \
    feed_membership, add_to_modlog


from app.permissions import user_access
def a_ban_expiry(expires_at):
    """`expires_at` read as a naive UTC datetime.

    The one spelling this used to accept, `'%Y-%m-%dT%H:%M:%S.%fZ'`, is the one
    this module emits -- but it is not the only way an ISO 8601 timestamp can be
    written. Whole seconds (`2030-01-01T00:00:00Z`) and a numeric offset
    (`2030-01-01T00:00:00+00:00`) are both ordinary, and both used to reach the
    caller as `time data '...' does not match format '%Y-%m-%dT%H:%M:%S.%fZ'`.

    A timestamp that carries an offset is converted to UTC and stripped of its
    tzinfo, because `CommunityBan.ban_until` is a naive column holding UTC.
    """
    text_value = expires_at.strip()
    if text_value.endswith(('Z', 'z')):
        text_value = text_value[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(text_value)
    except ValueError:
        raise Exception(f'expires_at is not an ISO 8601 timestamp: {expires_at}')
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def get_community_list(auth, data):
    type_ = data['type_'] if 'type_' in data else "All"
    sort = data['sort'] if 'sort' in data else "Hot"
    page = int(data['page']) if 'page' in data else 1
    limit = int(data['limit']) if 'limit' in data else 10
    show_nsfw = data['show_nsfw'] if 'show_nsfw' in data else False
    # NOT `show_nsfl = show_nsfw`. `hide_nsfl` is a separate account setting
    # from `hide_nsfw`, and tying the two here meant an account that had hidden
    # NSFL content was shown it again the moment it asked for NSFW.
    show_nsfl = data['show_nsfl'] if 'show_nsfl' in data else False
    # Defaulting this to True made `not show_genai` false for every caller, so
    # `hide_gen_ai` was honoured for nobody -- and no request schema carries
    # show_genai, so no caller could turn it off. It defaults the way show_nsfw
    # and show_nsfl do: the account's own setting decides.
    show_genai = data['show_genai'] if 'show_genai' in data else False

    user = authorise_api_user(auth, return_type='model') if auth else None
    user_id = user.id if user else None

    if limit > current_app.config["PAGE_LENGTH"]:
        limit = current_app.config["PAGE_LENGTH"]

    query = data['q'] if 'q' in data else ''
    if user_id and '@' in query and '.' in query and query.startswith('!'):
        search_for_community(query)
        query = query[1:]

    # Asked without an account, 'Subscribed' and the moderating listings used to
    # fall through to the `else` below and answer with EVERY community on the
    # instance -- an answer to a question nobody asked. app/api/alpha/utils/
    # reply.py refuses the same two by name.
    if user_id is None and type_ in ('Subscribed', 'Moderating', 'ModeratorView'):
        raise Exception('incorrect login')

    if user_id and type_ == 'Subscribed':
        communities = Community.query.filter_by(banned=False).join(CommunityMember).filter(
            CommunityMember.user_id == user_id)
    elif type_ == 'Local':
        communities = Community.query.filter_by(ap_id=None, banned=False).filter(
            on_domain(current_storefront(), Community))
    elif type_ == 'ModeratorView' or type_ == 'Moderating':
        communities = Community.query.filter(Community.id.in_(moderating_communities_ids(user_id)))
    else:
        communities = Community.query.filter_by(banned=False)

    # filter private communities: show only to members
    if user_id:
        # for authenticated users, show non-private communities OR private communities where they are members
        member_check = db.session.query(CommunityMember.community_id).filter(
            CommunityMember.user_id == user_id,
            CommunityMember.is_banned == False
        )
        communities = communities.filter(
            or_(
                Community.private == False,
                Community.id.in_(member_check)
            )
        )
    else:
        # for anonymous users, only show non-private communities
        communities = communities.filter(Community.private == False)
    communities = without_local_only_actors(communities, Community, visible=user_id is not None)   # spec §3.4

    if user_id:
        banned_from = communities_banned_from(user_id)
        if banned_from:
            communities = communities.filter(Community.id.not_in(banned_from))
        blocked_instance_ids = blocked_or_banned_instances(user_id)
        if blocked_instance_ids:
            communities = communities.filter(Community.instance_id.not_in(blocked_instance_ids))
        blocked_community_ids = blocked_communities(user_id)
        if blocked_community_ids:
            communities = communities.filter(Community.id.not_in(blocked_community_ids))
        # `== 1`, not truthiness. These columns are not flags: 0 is Show, 1 is
        # Hide completely, 2 is Blur and 3 is Semi-transparent (app/auth/
        # forms.py, hide_type_choices). Blur and Semi-transparent are ways of
        # SHOWING something, so reading any non-zero value as "hide" took every
        # NSFW community out of the listing of an account that had asked only
        # for a blurred thumbnail. app/api/alpha/views.py and
        # app/api/alpha/utils/post.py both test `== 1`.
        if user.hide_nsfw == 1 and not show_nsfw:
            communities = communities.filter(Community.nsfw == False)
        if user.hide_nsfl == 1 and not show_nsfl:
            communities = communities.filter(Community.nsfl == False)
        if user.hide_gen_ai == 1 and not show_genai:
            communities = communities.filter(Community.ai_generated == False)
    else:
        if not show_nsfw:
            communities = communities.filter_by(nsfw=False)
        if not show_nsfl:
            communities = communities.filter_by(nsfl=False)

    if query:
        # the name too: a local community has no ap_id, and a member may know it only by its /c/ name
        communities = communities.filter(or_(Community.title.ilike(f"%{query}%"), Community.ap_id.ilike(f"%{query}%"),
                                             Community.name.ilike(f"%{query}%")))

    if sort == 'New':
        communities = communities.order_by(desc(Community.created_at))
    elif sort.startswith("Top") and sort != "TopSubscribers":
        communities = communities.order_by(desc(Community.post_count))
    elif sort == 'Old':
        communities = communities.order_by(asc(Community.created_at))
    elif sort == "NewFederated":
        communities = communities.order_by(desc(Community.first_federated_at))
    elif sort == "OldFederated":
        communities = communities.order_by(asc(Community.first_federated_at))
    elif sort == "TopSubscribers":
        communities = communities.order_by(desc(Community.total_subscriptions_count))
    else:
        communities = communities.order_by(desc(Community.last_active))
    communities = communities.order_by(desc(domain_boost_expr(Community.instance_id)))

    communities = communities.paginate(page=page, per_page=limit, error_out=False)

    communitylist = []
    for community in communities:
        communitylist.append(community_view(community=community, variant=2, stub=False, user_id=user_id))
    list_json = {
        "communities": communitylist,
        'next_page': str(communities.next_num) if communities.next_num else None
    }

    return list_json


def get_community(auth, data):
    if 'id' not in data and 'name' not in data:
        raise Exception('id or name required')
    if 'id' in data:
        try:
            community = int(data['id'])
        except (TypeError, ValueError):
            # `int('abc')` reached the caller as
            # "invalid literal for int() with base 10: 'abc'".
            raise Exception('id must be a number')
    else:
        # `else`, not `elif 'name' in data`: the guard above already refused a
        # request carrying neither, so the elif had a false arm nothing could
        # reach.
        community = data['name']
        if community.lower() == MICROBLOGS_COMMUNITY_NAME:
            # The caller's domain's microblogs community, made on first use; the onion's is the primary's (spec
            # 2026-12-09-per-domain-microblogs-design.md)
            microblogs = find_microblogging_community(acting_domain())
            community = f"{microblogs.name}@{domain_authority(domain_by_id(microblogs.site_domain_id))}"
        elif '@' not in community:
            community = f"{community}@{domain_authority(acting_domain())}"

    user_id = authorise_api_user(auth) if auth else None

    try:
        community_json = community_view(community=community, variant=3, stub=False, user_id=user_id)
        return community_json
    except Exception:
        if 'name' in data:
            query = data['name']
            if user_id and '@' in query and '.' in query:
                if not query.startswith('!'):
                    query = '!' + query
                search_for_community(query)
        raise Exception('error - unknown community. Please wait a sec and try again.')


def post_community_follow(auth, data):
    community_id = data['community_id']
    follow = data['follow']

    community = a_community(community_id)
    if not follow:
        # `leave_community` reads the membership with `.one()`, so leaving a
        # community never joined answered "No row was found when one was
        # required".
        user = authorise_api_user(auth, return_type='model')
        if not CommunityMember.query.filter_by(user_id=user.id,
                                               community_id=community.id).first():
            raise Exception('You are not a member of this community')
    # A ban from the community, or a Group deleted on its home server, is refused by the shared join itself (D995)
    user_id = shared_community.join_community(community_id, SRC_API, auth) if follow else shared_community.leave_community(community_id, SRC_API, auth)
    community_json = community_view(community=community_id, variant=4, stub=False, user_id=user_id)
    return community_json

def post_community_leave_all(auth):
    user = authorise_api_user(auth, return_type='model') if auth else None

    if not user:
        raise Exception('incorrect login')

    # Bound before the loops below, which are the only other places it is
    # assigned: an account that has joined no community and no feed used to
    # reach the return at the end of this function with the name never bound.
    user_id = user.id

    all_communities = Community.query.filter_by(banned=False)
    user_joined_communities = joined_communities(user_id=user.id)

    joined_ids = []
    for jc in user_joined_communities:
        joined_ids.append(jc.id)

    # filter down to just the joined communities
    communities = all_communities.filter(Community.id.in_(joined_ids))

    for community in communities.all():
        subscription = community_membership(user, community)
        if subscription is not False and subscription < SUBSCRIPTION_MODERATOR:
            # send leave requests to celery - also handles db commits and cache busting, ignore returned value
            user_id = shared_community.leave_community(community_id=community.id, src=SRC_API, auth=auth, bulk_leave=True)

    joined_feed_ids = subscribed_feeds(user.id)

    if joined_feed_ids:
        for feed_id in joined_feed_ids:
            feed = db.session.get(Feed, feed_id)
            subscription = feed_membership(user, feed)
            if subscription != SUBSCRIPTION_OWNER:
                # send leave requests to celery - also handles db commits and cache busting, ignore returned value
                user_id = shared_feed.leave_feed(feed=feed, src=SRC_API, auth=auth, bulk_leave=True)

    return user_view(user=user, variant=6, user_id=user_id)


def post_community_block(auth, data):
    community_id = data['community_id']
    block = data['block']

    a_community(community_id)
    user_id = shared_community.block_community(community_id, SRC_API, auth) if block else shared_community.unblock_community(community_id, SRC_API, auth)
    community_json = community_view(community=community_id, variant=5, user_id=user_id)
    return community_json


def post_community(auth, data):
    name = data['name']
    title = data['title']
    description = data['description'] if 'description' in data else ''
    rules = data['rules'] if 'rules' in data else ''
    icon_url = data['icon_url'] if 'icon_url' in data else None
    banner_url = data['banner_url'] if 'banner_url' in data else None
    nsfw = data['nsfw'] if 'nsfw' in data else False
    restricted_to_mods = data['restricted_to_mods'] if 'restricted_to_mods' in data else False
    local_only = data['local_only'] if 'local_only' in data else False
    discussion_languages = data['discussion_languages'] if 'discussion_languages' in data else [2]  # FIXME: use site language
    question_answer = data['question_answer'] if 'question_answer' in data else False
    kind = data['kind'] if 'kind' in data else COMMUNITY_KIND_DISCUSSION
    podcast_category = data.get('podcast_category', '')
    ai_generated = data['ai_generated'] if 'ai_generated' in data else False
    downvote_accept_mode = data['downvote_accept_mode'] if 'downvote_accept_mode' in data else DOWNVOTE_ACCEPT_ALL

    input = {'name': name, 'title': title, 'description': description, 'rules': rules,
             'icon_url': icon_url, 'banner_url': banner_url,
             'nsfw': nsfw, 'restricted_to_mods': restricted_to_mods, 'local_only': local_only,
             'discussion_languages': discussion_languages, 'question_answer': question_answer, 'kind': kind,
             'podcast_category': podcast_category, 'ai_generated': ai_generated,
             'downvote_accept_mode': downvote_accept_mode}

    user_id, community_id = shared_community.make_community(input, SRC_API, auth)
    community_json = community_view(community=community_id, variant=4, user_id=user_id)
    return community_json


def put_community(auth, data):
    community_id = data['community_id']
    community = a_community(community_id)

    title = data['title'] if 'title' in data else community.title
    description = data['description'] if 'description' in data else community.description
    rules = data['rules'] if 'rules' in data else community.rules
    if 'icon_url' in data:
        icon_url = data['icon_url']
    elif community.icon_id:
        icon_url = community.icon.medium_url()
    else:
        icon_url = None
    if 'banner_url' in data:
        banner_url = data['banner_url']
    elif community.image_id:
        banner_url = community.image.medium_url()
    else:
        banner_url = None
    nsfw = data['nsfw'] if 'nsfw' in data else community.nsfw
    question_answer = data['question_answer'] if 'question_answer' in data else community.question_answer
    restricted_to_mods = data['restricted_to_mods'] if 'restricted_to_mods' in data else community.restricted_to_mods
    local_only = data['local_only'] if 'local_only' in data else community.local_only
    if 'discussion_languages' in data:
        discussion_languages = data['discussion_languages']
    else:
        discussion_languages = []
        for cm in community.languages:
            discussion_languages.append(cm.id)

    input = {'community_id': community_id, 'title': title, 'description': description, 'rules': rules,
             'icon_url': icon_url, 'banner_url': banner_url,
             'nsfw': nsfw, 'restricted_to_mods': restricted_to_mods, 'local_only': local_only,
             'discussion_languages': discussion_languages, 'question_answer': question_answer}
    # D641: the web form's settings are passed only when sent, so an edit that
    # omits one leaves it as it is.
    input.update({key: data[key] for key in shared_community.COMMUNITY_SETTINGS if key in data})
    if 'kind' in data:
        input['kind'] = data['kind']
    if 'podcast_category' in data:
        input['podcast_category'] = data['podcast_category']

    user_id = shared_community.edit_community(input, community, SRC_API, auth)
    community_json = community_view(community=community, variant=4, user_id=user_id)
    return community_json


def put_community_subscribe(auth, data):
    community_id = data['community_id']
    subscribe = data['subscribe']

    a_community(community_id)
    user_id = shared_community.subscribe_community(community_id, subscribe, SRC_API, auth)
    community_json = community_view(community=community_id, variant=4, user_id=user_id)
    return community_json


def post_community_delete(auth, data):
    community_id = data['community_id']
    deleted = data['deleted']

    a_community(community_id)
    if deleted:
        user_id = shared_community.delete_community(community_id, SRC_API, auth)
    else:
        user_id = shared_community.restore_community(community_id, SRC_API, auth)
    community_json = community_view(community=community_id, variant=4, user_id=user_id)
    return community_json


def get_community_moderate_bans(auth, data):
    # get the community_id from the data
    community_id = int(data['community_id'])
    community = a_community(community_id)

    # get the user_id from the auth
    user = authorise_api_user(auth, return_type='model')

    # get the page for pagination from the data.page
    page = int(data['page']) if 'page' in data else 1
    limit = int(data['limit']) if 'limit' in data else 10

    if limit > current_app.config["PAGE_LENGTH"]:
        limit = current_app.config["PAGE_LENGTH"]

    # validate that the user is a mod or owner of the community, or an instance admin
    if not (community.is_owner(user) or community.is_moderator(user) or user_access('moderate all communities', user.id, on=community)):
        raise Exception('incorrect_login')
    if not community.is_local():
        raise Exception('Community not local to this instance.')

    # get the list of all banned users and their stats
    community_bans = without_local_only_actors(   # none hidden here (follow-up F6)
        CommunityBan.query.filter_by(community_id=community_id).join(User, User.id == CommunityBan.user_id),
        User, True).paginate(page=page, per_page=limit, error_out=False)

    # setup the items for the json
    items = []
    for cb in community_bans:
        ban_json = {}
        ban_json['reason'] = cb.reason
        ban_json['community'] = community_view(community, variant=1)
        ban_json['banned_user'] = user_view(user=cb.user_id, variant=1)
        ban_json['banned_by'] = user_view(user=cb.banned_by, variant=1)
        if not cb.ban_until:
            # Permanent ban
            ban_json['expired'] = False
            ban_json['expires_at'] = None
            ban_json['expired_at'] = None
        elif cb.ban_until < utcnow():
            ban_json['expired'] = True
            ban_json['expired_at'] = utc_z(cb.ban_until, 'microseconds')
        else:
            ban_json['expired'] = False
            ban_json['expires_at'] = utc_z(cb.ban_until, 'microseconds')

        items.append(ban_json)

    # return that info as json
    res = {}
    res['items'] = items
    res['next_page'] = str(community_bans.next_num) if community_bans.next_num is not None else None

    return res


def put_community_moderate_unban(auth, data):
    # get the user to unban
    user_id = data['user_id']
    blocked = a_user(user_id)

    # get the community from the data
    community = a_community(data['community_id'])

    # get the user from the auth and make sure they are allowed to conduct this action
    user = authorise_api_user(auth, return_type='model')

    # validate that the user is a mod or owner of the community, or an instance admin
    if not (community.is_owner(user) or community.is_moderator(user) or user_access('moderate all communities', user.id, on=community)):
        raise Exception('incorrect_login')
    if not community.is_local():
        raise Exception('Community not local to this instance.')

    # find the ban record
    cb = CommunityBan.query.filter_by(community_id=community.id, user_id=blocked.id).first()

    if not cb:
        raise Exception("Specified ban does not exist")

    # build the response before deleting the record in the db
    expired_at = utcnow()
    res = {}
    res['reason'] = cb.reason
    res['expired_at'] = utc_z(expired_at, 'microseconds')
    res['community'] = community_view(community, variant=1)
    res['banned_user'] = user_view(user=cb.user_id, variant=1)
    res['banned_by'] = user_view(user=cb.banned_by, variant=1)
    res['expired'] = True

    # unban in the db
    db.session.query(CommunityBan).filter(CommunityBan.community_id == community.id,
                                          CommunityBan.user_id == blocked.id).delete()
    community_membership_record = CommunityMember.query.filter_by(community_id=community.id, user_id=blocked.id).first()
    if community_membership_record:
        community_membership_record.is_banned = False
    db.session.commit()

    # federate the unban
    # `expiry` is handed to ap_datetime() by the task, which calls .isoformat()
    # on it: passing the already-formatted res['expired_at'] string made every
    # unban raise AttributeError inside the task, so no Undo Block was ever
    # federated and remote instances kept the ban forever.
    task_selector('unban_from_community', user_id=user_id, mod_id=user.id, community_id=community.id,
                  expiry=expired_at, reason=res['reason'])

    add_to_modlog('unban_user',
                  actor=user,
                  target_user=blocked,
                  community=community,
                  link_text=blocked.display_name(),
                  link=blocked.link())

    # notify the unbanned user if they are local to this instance
    if blocked.is_local():
        # Notify unbanned person
        targets_data = {'gen': '0', 'community_id': community.id}
        notify = Notification(title=shorten_string('You have been unbanned from ' + community.display_name()),
                              url=f'/chat/ban_from_mod/{blocked.id}/{community.id}', user_id=blocked.id,
                              author_id=user.id, notif_type=NOTIF_UNBAN,
                              subtype='user_unbanned_from_community',
                              targets=targets_data)
        db.session.add(notify)
        if not current_app.debug:  # user.unread_notifications += 1 hangs app if 'user' is the same person
            blocked.unread_notifications += 1  # who pressed 'Re-submit this activity'.

        db.session.commit()

        cache.delete_memoized(communities_banned_from, blocked.id)
        cache.delete_memoized(communities_banned_from_all_users)
        cache.delete_memoized(joined_communities, blocked.id)
        cache.delete_memoized(moderating_communities, blocked.id)

        # return the res{} json
    return res


def post_community_moderate_ban(auth, data):
    # get the user to ban
    user_id = data['user_id']
    blocked = a_user(user_id)

    # get the community from the data
    community = a_community(data['community_id'])

    # get the user from the auth and make sure they are allowed to conduct this action
    blocker = authorise_api_user(auth, return_type='model')

    # validate that the user is a mod or owner of the community, or an instance admin
    if not (community.is_owner(blocker) or community.is_moderator(blocker) or user_access('moderate all communities', blocker.id, on=community)):
        raise Exception('incorrect_login')
    if not community.is_local():
        raise Exception('Community not local to this instance.')

    # check if ban is permanent or get the ban_until time if it exists, fall back to default of one year
    if data.get('permanent', False):
        ban_until = None
    elif isinstance(data.get('expires_at', None), str):
        ban_until = a_ban_expiry(data['expires_at'])
        if ban_until < utcnow():
            raise Exception("expires_at must be a time in the future. - "
                            f"Current time: {utc_z(utcnow(), 'microseconds')} - "
                            f"Time provided: {utc_z(ban_until, 'microseconds')}")
    else:
        ban_until = utcnow() + relativedelta(years=1)

    # create the community ban
    cb = CommunityBan.query.filter(CommunityBan.user_id == blocked.id, CommunityBan.community_id == community.id).first()
    if not cb:
        cb = CommunityBan(user_id=blocked.id, community_id=community.id, banned_by=blocker.id,
                          reason=data['reason'], ban_until=ban_until)
        db.session.add(cb)
    elif cb.ban_until != ban_until:
        cb.ban_until = ban_until
    community_membership_record = CommunityMember.query.filter_by(community_id=community.id, user_id=blocked.id).first()
    if community_membership_record:
        community_membership_record.is_banned = True
    db.session.commit()

    # federate the ban
    task_selector('ban_from_community', user_id=user_id, mod_id=blocker.id, community_id=community.id, expiry=ban_until,
                  reason=data['reason'])

    if blocked.is_local():
        db.session.query(CommunityJoinRequest).filter(CommunityJoinRequest.community_id == community.id,
                                                      CommunityJoinRequest.user_id == blocked.id).delete()

        # Notify banned person
        targets_data = {'gen': '0', 'community_id': community.id}
        notify = Notification(title=shorten_string('You have been banned from ' + community.title),
                              url=f'/chat/ban_from_mod/{blocked.id}/{community.id}', user_id=blocked.id,
                              author_id=blocker.id, notif_type=NOTIF_BAN, subtype='user_banned_from_community',
                              targets=targets_data)
        db.session.add(notify)
        if not current_app.debug:  # user.unread_notifications += 1 hangs app if 'user' is the same person
            blocked.unread_notifications += 1  # who pressed 'Re-submit this activity'.

        # Remove their notification subscription,  if any
        db.session.query(NotificationSubscription).filter(NotificationSubscription.entity_id == community.id,
                                                          NotificationSubscription.user_id == blocked.id,
                                                          NotificationSubscription.type == NOTIF_COMMUNITY).delete()
        db.session.commit()

    cache.delete_memoized(communities_banned_from, blocked.id)
    cache.delete_memoized(communities_banned_from_all_users)
    cache.delete_memoized(joined_communities, blocked.id)
    cache.delete_memoized(moderating_communities, blocked.id)

    # Add to the modlog
    add_to_modlog('ban_user',
                  actor=blocker,
                  target_user=blocked,
                  community=community,
                  link_text=blocked.display_name(),
                  link=blocked.link())

    # build the response
    res = {}
    res['reason'] = cb.reason
    res['expires_at'] = utc_z(cb.ban_until, 'microseconds') if cb.ban_until else None
    res['community'] = community_view(community, variant=1)
    res['banned_user'] = user_view(user=cb.user_id, variant=1)
    res['banned_by'] = user_view(user=cb.banned_by, variant=1)
    res['expired'] = False

    # return the res{} json
    return res


def post_community_moderate_post_nsfw(auth, data):
    # get the user from the auth and make sure they are allowed to conduct this action
    mod_user = authorise_api_user(auth, return_type='model')

    # get the post from the data
    post_id = int(data['post_id'])
    post = a_post(post_id)
    # D19: moderators get no exemption from followers-only visibility
    if not can_view(post, mod_user.id):
        raise Exception('post not found')

    # get the community from the post
    community = db.session.get(Community, post.community_id)

    # validate that the user is a mod or owner of the community, or an instance admin
    if not (community.is_owner(mod_user) or community.is_moderator(mod_user) or user_access('moderate all communities', mod_user.id, on=community)):
        raise Exception('incorrect_login')
    if not community.is_local():
        raise Exception('Community not local to this instance.')

    # set the post.nsfw to nsfw_status
    labels_before = post_labels(post)
    post.nsfw = data['nsfw_status']
    db.session.commit()
    record_label_change(post, labels_before, mod_user)

    # build the post view response
    res = post_view(post=post, variant=2, stub=True, user_id=mod_user.id)

    return res


def post_community_mod(auth, data):
    community_id = data['community_id']
    person_id = data['person_id']
    added = data['added']

    if added:
        shared_community.add_mod_to_community(community_id, person_id, SRC_API, auth)
    else:
        shared_community.remove_mod_from_community(community_id, person_id, SRC_API, auth)
    cache.delete_memoized(cached_modlist_for_community)
    community_json = {   # without the moderators hidden here (follow-up F6)
        'moderators': shown_community_modlist(community_id, authorise_api_user(auth))
    }
    return community_json


def post_community_flair_create(auth, data):
    user = authorise_api_user(auth, return_type='model')
    community = a_community(data['community_id'])

    if not (community.is_owner(user) or community.is_moderator(user) or user_access('moderate all communities', user.id, on=community)):
        raise Exception('insufficient permissions')

    data['flair_title'] = data['flair_title'].strip()

    if 'text_color' not in data:
        data['text_color'] = "#000000"
    elif len(data['text_color']) == 4:
        # Go ahead and expand this out to the full notation for consistency
        data['text_color'] = expand_hex_color(data['text_color'])

    if 'background_color' not in data:
        data['background_color'] = "#DEDDDA"
    elif len(data['background_color']) == 4:
        # Go ahead and expand this out to the full notation for consistency
        data['background_color'] = expand_hex_color(data['background_color'])

    if 'blur_images' not in data:
        data['blur_images'] = False
    
    try:
        # Matched on the community and the title alone. The colours used to be
        # part of the match, so the same title in a different colour was not a
        # duplicate -- and the title was matched unstripped while it is stored
        # stripped below, so ' news ' was not a duplicate of 'news' either.
        CommunityFlair.query.filter_by(community_id=community.id, flair=data['flair_title']).one()
        raise Exception("Flair already exists")
    except NoResultFound:
        # Flair is new, create it
        new_flair = CommunityFlair(community_id = community.id)
        db.session.add(new_flair)
        new_flair.flair = data['flair_title'].strip()
        new_flair.text_color = data['text_color']
        new_flair.background_color = data['background_color']
        new_flair.blur_images = data['blur_images']

        # Need a commit here or else the flair id is not defined for the ap_id
        db.session.commit()
        
        new_flair.ap_id = new_flair.get_ap_id()
        db.session.commit()

        task_selector('edit_community', user_id=user.id, community_id=community.id)
    
    return flair_view(new_flair)


def put_community_flair_edit(auth, data):
    user = authorise_api_user(auth, return_type='model')
    flair = found_here(CommunityFlair, data['flair_id'])   # hidden here or nobody's: one answer (follow-up F6, m8)

    if not flair:
        raise Exception(f"No matching flair with id={data['flair_id']} found.")
    
    community = db.session.get(Community, flair.community_id)

    if not (community.is_owner(user) or community.is_moderator(user) or user_access('moderate all communities', user.id, on=community)):
        raise Exception('insufficient permissions')
    
    if 'flair_title' in data:
        flair.flair = data['flair_title']
    
    if 'text_color' in data:
        if len(data['text_color']) == 4:
            data['text_color'] = expand_hex_color(data['text_color'])
        
        flair.text_color = data['text_color']
    
    if 'background_color' in data:
        if len(data['background_color']) == 4:
            data['background_color'] = expand_hex_color(data['background_color'])
        
        flair.background_color = data['background_color']
    
    if 'blur_images' in data:
        flair.blur_images = data['blur_images']
    
    if not flair.ap_id:
        flair.ap_id = flair.get_ap_id()
    
    db.session.commit()

    task_selector('edit_community', user_id=user.id, community_id=community.id)

    return flair_view(flair)


def post_community_flair_delete(auth, data):
    user = authorise_api_user(auth, return_type='model')
    flair = found_here(CommunityFlair, data['flair_id'])   # hidden here or nobody's: one answer (follow-up F6, m8)

    if not flair:
        raise Exception(f"No matching flair with id={data['flair_id']} found.")
    
    community = db.session.get(Community, flair.community_id)

    if not (community.is_owner(user) or community.is_moderator(user) or user_access('moderate all communities', user.id, on=community)):
        raise Exception('insufficient permissions')
    
    db.session.execute(text('DELETE FROM "post_flair" WHERE flair_id = :flair_id'), {'flair_id': flair.id})
    db.session.query(CommunityFlair).filter(CommunityFlair.id == flair.id).delete()
    db.session.commit()

    task_selector('edit_community', user_id=user.id, community_id=community.id)

    # Return Community View that includes updated flair list
    community_json = community_view(community=community, variant=3, stub=False, user_id=user.id)
    return community_json
