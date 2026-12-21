from flask import current_app, g

from app.extensions import db
from app.api.alpha.views import feed_view
from app.constants import *
from app.feed.util import feeds_for_form
from app.feed_domains import feed_view_domain, feeds_shown_here_clause
from app.api.alpha.utils.found import a_feed
from app.local_only import found_here
from app.local_names import actor_handle, named_by_actor
from app.models import User, Feed, FeedItem, Community
# The module, not the names: app.shared.feed reaches this file through a blueprint
# package before they are defined (import cycle: app.shared.feed)
import app.shared.feed as shared_feed
from app.utils import authorise_api_user, blocked_communities, blocked_or_banned_instances, filtered_out_communities, \
    communities_banned_from, moderating_communities_ids, joined_or_modding_communities, feed_tree_public, feed_tree, \
    feed_membership, feed_readable_by, subscribed_feeds


def get_feed_list(auth, data, user_id=None) -> dict:

    mine_only = data['mine_only'] if 'mine_only' in data else False
    include_communities = data['include_communities'] if 'include_communities' in data else True

    if auth:
        user_id = authorise_api_user(auth)

    # get the user to check if the user has hide_read posts set later down the function
    if user_id:
        user = db.session.get(User, user_id)
        g.user = user

        blocked_community_ids = blocked_communities(user_id)
        blocked_instance_ids = blocked_or_banned_instances(user_id)
    else:
        blocked_community_ids = []
        blocked_instance_ids = []

    if user_id and mine_only:
        feeds = feed_tree(user_id)
    else:
        # the domain whose feeds the list shows: the token user's home, else the request's storefront (goal 11)
        domain = feed_view_domain(user if user_id else None)
        feeds = feed_tree_public(domain=domain, signed_in=bool(user_id))   # the API has no session

    if user_id:
        subscribed = subscribed_feeds(user_id)
        banned_from = communities_banned_from(user_id)
        communities_moderating = moderating_communities_ids(user_id)
        communities_joined = joined_or_modding_communities(user_id)
    else:
        subscribed = []
        banned_from = []
        communities_moderating = []
        communities_joined = []

    def process_nested_feeds(feed_tree):
        """Process nested feed tree while preserving nested structure"""
        processed_feeds = []
        
        for item in feed_tree:
            view = feed_view(feed=item['feed'], variant=1, user_id=user_id, subscribed=subscribed,
                             include_communities=include_communities, communities_moderating=communities_moderating,
                             banned_from=banned_from, communities_joined=communities_joined,
                             blocked_community_ids=blocked_community_ids,
                             blocked_instance_ids=blocked_instance_ids)
            
            # Process nested children
            if item['children']:
                view['children'] = process_nested_feeds(item['children'])
            else:
                view['children'] = []
            
            processed_feeds.append(view)
        
        return processed_feeds
    
    feedlist = process_nested_feeds(feeds)

    list_json = {
        "feeds": feedlist
    }

    return list_json


def _feed_named(name: str):
    """The clause for the feed the API's `name` names, by the one resolver (`named_by_actor`): a bare name is the request
    host's own feed, `name@host` that hosted domain's, any other `name@host` the remote feed (goal 11). Raises
    invalid_request for one with more than one `@`."""
    actor = name.strip().lower()
    if actor[:1] in ('@', '!'):
        actor = actor[1:]   # the resolver drops one leading sigil, so it is not a second `@`
    if actor.count('@') > 1:
        raise Exception('invalid_request')
    return named_by_actor(Feed, name.strip().lower())


def get_feed(auth, data, user_id=None):
    id = data['id'] if 'id' in data else False
    name = data['name'] if 'name' in data else ''

    if auth:
        user_id = authorise_api_user(auth)

    if user_id:
        user = db.session.get(User, user_id)
        g.user = user

        blocked_community_ids = blocked_communities(user_id)
        blocked_instance_ids = blocked_or_banned_instances(user_id)

        subscribed = subscribed_feeds(user_id)
        banned_from = communities_banned_from(user_id)
        communities_moderating = moderating_communities_ids(user_id)
        communities_joined = joined_or_modding_communities(user_id)
    else:
        subscribed = []
        banned_from = []
        communities_moderating = []
        communities_joined = []
        blocked_community_ids = []
        blocked_instance_ids = []

    if id:
        feed = found_here(Feed, id)   # one hidden here is as one nobody holds (task 7)
    elif name:
        # D1174: more than one `@` names nothing. A bare name is the request host's own feed, `name@host` that hosted
        # domain's, and any other `name@host` the remote feed (goal 11). Never one hidden here (task 7).
        feed = Feed.query.filter(_feed_named(name), feeds_shown_here_clause(True)).first()
    else:
        raise Exception('invalid_request')
    # a feed this caller may not read answers as one nobody holds (task 7): one hidden here, and a private one that is
    # not the caller's, which the API shows its owner alone (feed_view)
    if not feed_readable_by(feed, user_id) or not (feed.public or feed.user_id == user_id):
        raise Exception('feed_not_found')
    return feed_view(feed, variant=2, user_id=user_id, subscribed=subscribed,
                     include_communities=True, communities_moderating=communities_moderating,
                     banned_from=banned_from, communities_joined=communities_joined,
                     blocked_community_ids=blocked_community_ids,
                     blocked_instance_ids=blocked_instance_ids)['feed']


def post_feed_follow(auth, data):
    feed_id = data['feed_id']
    follow = data['follow']

    user = authorise_api_user(auth, return_type='model')
    feed = a_feed(feed_id, 'could not find feed')

    # D1173. Nothing here asked whether this account may see the feed at all.
    # `get_feed` refuses a private one to anybody but its owner --
    # `PROBE bb1 outcome: Exception: access_denied` -- and this endpoint, one
    # function below it, took the id and joined:
    #
    #     PROBE bb2 outcome: accepted | member now: True
    #
    # which is not merely an unwanted membership row. `show_feed`
    # (app/feed/routes.py:447) serves a private feed to anyone for whom
    # `feed.subscribed(current_user.id)` is true, so following by id was a way
    # around the restriction entirely:
    #
    #     PROBE bb7 subscribed before: 0 | after: 1
    #
    # Fact 478 again: the same question asked at two ends, guarded at one.
    # Leaving is not gated -- somebody who is already a member may always get
    # out, including of a feed that has since been made private.
    # A feed the caller may not read answers as one nobody holds, joining or leaving (per-domain feeds Task 7, review
    # I2: `access_denied` told which ids are private feeds); one it still holds a membership row of it may leave.
    if not feed_readable_by(feed, user.id) and (follow or feed_membership(user, feed) == SUBSCRIPTION_NONMEMBER):
        raise Exception('could not find feed')

    if follow:
        shared_feed.join_feed(feed.link(), user.id, SRC_API)
    else:
        shared_feed.leave_feed(feed, SRC_API, auth)

    return feed


def _require_own_parent_feed(parent_feed_id, current_feed_id, user_id, domain):
    # The web form offers only the feed owner's own feeds (feeds_for_form), and for an
    # edit not the feed itself; the API holds to the same list. None/0 means no parent.
    # This is the API's first guard and answers parent_feed_not_allowed alike for a missing, non-integer, other-domain
    # or other-owner parent; shared make_feed/edit_feed's parent_feed_invalid is the second, which no HTTP caller reaches.
    # `user_id` is the owner: the caller creating a feed, the feed's owner when an admin edits it.
    if not parent_feed_id:
        return
    try:
        parent_feed_id = int(parent_feed_id)
    except (TypeError, ValueError):
        raise Exception('parent_feed_not_allowed')
    if parent_feed_id not in {feed_id for feed_id, _title in feeds_for_form(current_feed_id, user_id, domain)}:
        raise Exception('parent_feed_not_allowed')


def post_feed(auth, data):
    user = authorise_api_user(auth, return_type='model')
    public = data['public'] if 'public' in data else True
    # D1371. The slugify/lower/owner-suffix rule used to be applied here as well
    # as in `make_feed` and `edit_feed`. `make_feed` owns it now, so the name a
    # feed is created under cannot depend on which caller made it.
    url = data['name']
    title = data['title']
    description = data['description'] if 'description' in data else ''
    icon_url = data['icon_url'] if 'icon_url' in data else None
    banner_url = data['banner_url'] if 'banner_url' in data else None
    nsfw = data['nsfw'] if 'nsfw' in data else False
    nsfl = data['nsfl'] if 'nsfl' in data else False
    communities = data['communities'] if 'communities' in data else ''
    is_instance_feed = data['is_instance_feed'] if 'is_instance_feed' in data else False
    show_child_posts = data['show_child_posts'] if 'show_child_posts' in data else False
    parent_feed_id = data['parent_feed_id'] if 'parent_feed_id' in data else None

    if 'parent_feed_id' in data:
        _require_own_parent_feed(parent_feed_id, 0, user.id, user.home_domain())

    # D708: the site's NSFW/NSFL switches apply here as on the web, refused out loud rather than quietly dropped
    if nsfw and g.site.enable_nsfw is False:
        raise Exception('nsfw_not_allowed')
    if nsfl and g.site.enable_nsfl is False:
        raise Exception('nsfl_not_allowed')

    input_data = {'url': url, 'title': title, 'public': public, 'description': description,
                  'icon_url': icon_url, 'banner_url': banner_url, 'nsfw': nsfw, 'nsfl': nsfl,
                  'communities': communities, 'is_instance_feed': is_instance_feed,
                  'show_child_posts': show_child_posts, 'parent_feed_id': parent_feed_id}

    feed = shared_feed.make_feed(input_data, SRC_API, auth)

    return get_feed(auth, {'id': feed.id})


def put_feed(auth, data):
    feed_id = data['feed_id']
    feed = a_feed(feed_id, 'not_found')
    # edit_feed's own refusal, made before the parent is checked: checked first, the parent's answer told a stranger
    # which feed ids are the owner's
    user = authorise_api_user(auth, return_type='model')
    if not shared_feed.may_edit_feed(feed, user.id):
        # one the caller may not read is as one nobody holds (review I2); a feed it can see is just not its to edit
        raise Exception('incorrect_login' if feed_readable_by(feed, user.id) else 'not_found')

    url = data['url'] if 'url' in data else feed.name
    title = data['title'] if 'title' in data else feed.title
    description = data['description'] if 'description' in data else (feed.description or '')
    icon_url = data['icon_url'] if 'icon_url' in data else (feed.icon.source_url if feed.icon_id else None)
    banner_url = data['banner_url'] if 'banner_url' in data else (feed.image.source_url if feed.image_id else None)
    nsfw = data['nsfw'] if 'nsfw' in data else feed.nsfw
    nsfl = data['nsfl'] if 'nsfl' in data else feed.nsfl
    public = data['public'] if 'public' in data else feed.public
    is_instance_feed = data['is_instance_feed'] if 'is_instance_feed' in data else feed.is_instance_feed
    show_child_posts = data['show_child_posts'] if 'show_child_posts' in data else feed.show_posts_in_children
    parent_feed_id = data['parent_feed_id'] if 'parent_feed_id' in data else feed.parent_feed_id
    if 'parent_feed_id' in data:
        _require_own_parent_feed(parent_feed_id, feed.id, feed.user_id, feed.home_domain())   # as the web edit form: the owner's feeds
    if 'communities' in data:
        communities = data['communities']
    else:
        feed_items = FeedItem.query.filter_by(feed_id=feed_id).all()
        ap_ids = [actor_handle(c) for fi in feed_items if (c := db.session.get(Community, fi.community_id))]
        communities = '\n'.join(ap_ids)

    input_data = {'url': url, 'title': title, 'public': public, 'description': description,
                  'icon_url': icon_url, 'banner_url': banner_url, 'nsfw': nsfw, 'nsfl': nsfl,
                  'communities': communities, 'is_instance_feed': is_instance_feed,
                  'show_child_posts': show_child_posts, 'parent_feed_id': parent_feed_id}

    shared_feed.edit_feed(input_data, feed, SRC_API, auth)
    return get_feed(auth, {'id': feed_id})


def post_feed_delete(auth, data):
    feed_id = data['feed_id']
    deleted = data['deleted']

    user_id = authorise_api_user(auth)
    feed = a_feed(feed_id, 'not_found')
    if feed.user_id != user_id:
        raise Exception('not_found')

    # Capture view before deletion since delete_feed removes the record
    feed_json = get_feed(auth, {'id': feed_id})

    if deleted:
        shared_feed.delete_feed(feed_id, SRC_API, auth)

    return feed_json


def put_feed_subscribe(auth, data):
    feed_id = data["feed_id"]
    subscribe = data["subscribe"]

    # Auth is done in subscribe_feed and get_feed. A feed hidden here (an onion feed off the onion, per-domain feeds
    # Task 7) is answered as one nobody holds, before anything is subscribed to.
    a_feed(feed_id, 'feed_not_found')
    _ = shared_feed.subscribe_feed(feed_id, subscribe, SRC_API, auth)

    return get_feed(auth, {'id': feed_id})