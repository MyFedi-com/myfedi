"""Lemmy 1.0's multi-communities are PieFed's feeds: a feed's name, title, description, owner and communities, read,
made, edited, deleted, filled and followed through alpha's feed handlers, with their rules (a private feed is its
owner's alone; a public one is edited by its owner or a manager of the instance's feeds). A feed's child feeds are
not nested, as Lemmy has no such thing: the list shows them beside their parents."""
from flask import request

from app.extensions import db
from app.api.alpha.utils.community import get_community
from app.api.alpha.utils.feed import get_feed, get_feed_list, post_feed, post_feed_delete, post_feed_follow, put_feed
from app.api.alpha.utils.found import a_community, a_feed
from app.api.alpha.views import community_view, user_view
from app.lemmy import arguments
from app.lemmy.v4 import bp, paging, shapes
from app.lemmy.v4.answers import answer, success
from app.local_names import actor_handle
from app.models import Community, Feed, FeedItem
import app.shared.feed as shared_feed
from app.utils import authorise_api_user, feed_readable_by, subscribed_feeds

LISTED = {'all', 'local', 'subscribed'}
DEFAULT_LIMIT = 20


def multi_view(alpha: dict, user_id: int | None) -> dict:
    """MultiCommunityView, from alpha's feed (views.feed_view variant 1), whose rules it was read by."""
    feed = db.session.get(Feed, alpha['id'])
    published = alpha['published']
    return {'multi': {'id': alpha['id'], 'creator_id': alpha['user_id'], 'instance_id': feed.instance_id or 1,
                      'name': alpha['name'], 'title': alpha['title'], 'summary': None,
                      'sidebar': alpha.get('description') or None, 'local': bool(alpha['local']), 'deleted': False,
                      'ap_id': alpha['actor_id'], 'last_refreshed_at': alpha['updated'] or published,
                      'published_at': published, 'updated_at': alpha['updated'],
                      'subscribers': alpha['subscriptions_count'] or 0,
                      'subscribers_local': alpha['subscriptions_count'] or 0,
                      'communities': alpha['communities_count'] or 0},
            'follow_state': 'accepted' if user_id and alpha['subscribed'] else None,
            'owner': shapes.person(user_view(user=alpha['user_id'], variant=1))}


def _flattened(tree: list) -> list:
    """Alpha's tree of feeds as one list, each feed before its children."""
    return [node for item in tree for node in [item] + _flattened(item.get('children', []))]


def followed_feeds(user) -> list:
    """MultiCommunityViews of the feeds `user` follows that they may still read (alpha's rule), for MyUserInfo."""
    views = []
    for feed_id in sorted(set(subscribed_feeds(user.id))):
        try:
            views.append(multi_view(get_feed(None, {'id': feed_id}, user_id=user.id), user.id))
        except Exception:   # one alpha would not show them now (hidden here, or private and not theirs)
            continue
    return views


def _feed(auth: str | None, given: dict) -> dict:
    """Alpha's feed by `id` or `name`, by its rules (one the viewer may not read is not found)."""
    data = {key: given[key] for key in ('id', 'name') if given.get(key) not in (None, '')}
    if 'id' in data:
        if not str(data['id']).isdigit():
            raise Exception('invalid_request')
        data['id'] = int(data['id'])
    return get_feed(auth, data)


def _response(alpha: dict, user_id: int | None):
    """MultiCommunityResponse, from alpha's feed."""
    return answer({'multi_community_view': multi_view(alpha, user_id)})


@bp.route('/multi_community')
def get_multi_community():
    """GetMultiCommunityResponse: the feed and its communities as the viewer sees them."""
    auth = arguments.auth()
    user_id = authorise_api_user(auth) if auth else None
    alpha = _feed(auth, request.args)
    communities = [shapes.community_view(community_view(community=row['id'], variant=2, user_id=user_id))
                   for row in alpha['communities']]
    return answer({'multi_community_view': multi_view(alpha, user_id), 'communities': communities})


@bp.route('/multi_community/list')
def list_multi_communities():
    """PagedResponse<MultiCommunityView>: the feeds shown here (alpha's list), the person's followed ones for
    `subscribed`, a creator's or those whose name or title has a search term."""
    auth = arguments.auth()
    user_id = authorise_api_user(auth) if auth else None
    listing = request.args.get('type_') or 'all'
    if listing not in LISTED:
        raise Exception('invalid_request')
    if listing == 'subscribed' and not user_id:
        raise Exception('not_logged_in')
    feeds = _flattened(get_feed_list(auth, {'include_communities': False})['feeds'])
    if listing == 'local':
        feeds = [feed for feed in feeds if feed['local']]
    if listing == 'subscribed':
        feeds = [feed for feed in feeds if feed['subscribed']]
    creator = request.args.get('creator_id') or ''
    if creator:
        feeds = [feed for feed in feeds if str(feed['user_id']) == creator]
    term = (request.args.get('search_term') or '').strip().lower()
    if term:
        feeds = [feed for feed in feeds if term in feed['name'].lower() or term in (feed['title'] or '').lower()]
    page, limit = paging.page(), paging.limit(DEFAULT_LIMIT)
    shown = feeds[(page - 1) * limit:page * limit]
    return answer(paging.paged([multi_view(feed, user_id) for feed in shown], len(feeds) > page * limit))


@bp.route('/multi_community', methods=['POST'])
def create_multi_community():
    """A feed made by alpha's handler (the web's rules): its description is Lemmy's sidebar, or summary."""
    fields = arguments.fields()
    name = fields.get('name')
    if not isinstance(name, str) or not name.strip():
        raise Exception('invalid_request')
    alpha = post_feed(arguments.auth(), {'name': name.strip(), 'title': fields.get('title') or name.strip(),
                                         'description': fields.get('sidebar') or fields.get('summary') or ''})
    return _response(alpha, authorise_api_user(arguments.auth()))


def _owned(fields: dict, key: str = 'id') -> Feed:
    """The feed a field of the request names; not_found for none. It does not check the owner: alpha's handlers do."""
    value = fields.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise Exception('invalid_request')
    return a_feed(value, 'not_found')


@bp.route('/multi_community', methods=['PUT'])
def edit_multi_community():
    """A feed edited, or deleted with `deleted`, by alpha's handlers (only its owner may)."""
    fields = arguments.fields()
    feed = _owned(fields)
    auth, user_id = arguments.auth(), authorise_api_user(arguments.auth())
    if fields.get('deleted') is True:
        view = multi_view(_feed(auth, {'id': feed.id}), user_id)
        post_feed_delete(auth, {'feed_id': feed.id, 'deleted': True})
        view['multi']['deleted'] = True
        return answer({'multi_community_view': view})
    data = {'feed_id': feed.id}
    if isinstance(fields.get('title'), str):
        data['title'] = fields['title']
    description = fields.get('sidebar', fields.get('summary'))
    if isinstance(description, str):
        data['description'] = description
    return _response(put_feed(auth, data), user_id)


def _entries(feed: Feed) -> list[str]:
    """The feed's communities, by the handles its edit form names them by."""
    return [actor_handle(community) for item in FeedItem.query.filter_by(feed_id=feed.id).order_by(FeedItem.id)
            if (community := db.session.get(Community, item.community_id)) is not None]


def _entry(fields: dict) -> tuple[Feed, Community]:
    """The feed and community an entry names, the feed one the person may edit (alpha's edit's refusals, before its
    communities are read)."""
    feed = _owned(fields)
    value = fields.get('community_id')
    if not isinstance(value, int) or isinstance(value, bool):
        raise Exception('invalid_request')
    user_id = authorise_api_user(arguments.auth())
    if not shared_feed.may_edit_feed(feed, user_id):
        raise Exception('incorrect_login' if feed_readable_by(feed, user_id) else 'not_found')
    return feed, a_community(value)


@bp.route('/multi_community/entry', methods=['POST'])
def add_entry():
    """A community added to a feed, by alpha's edit (only its owner may): CommunityResponse of the community."""
    feed, community = _entry(arguments.fields())
    handles = _entries(feed)
    handle = actor_handle(community)
    if handle not in handles:
        put_feed(arguments.auth(), {'feed_id': feed.id, 'communities': '\n'.join(handles + [handle])})
    alpha = get_community(arguments.auth(), {'id': community.id})
    return answer({'community_view': shapes.community_view(alpha['community_view']), 'discussion_languages': []})


@bp.route('/multi_community/entry', methods=['DELETE'])
def remove_entry():
    """A community taken out of a feed, by alpha's edit; one not in it is not found."""
    feed, community = _entry(arguments.fields())
    handles = _entries(feed)
    handle = actor_handle(community)
    if handle not in handles:
        raise Exception('not_found')
    put_feed(arguments.auth(), {'feed_id': feed.id, 'communities': '\n'.join(h for h in handles if h != handle)})
    return success()


@bp.route('/multi_community/follow', methods=['POST'])
def follow_multi_community():
    """A feed joined or left, by alpha's handler: MultiCommunityResponse."""
    fields = arguments.fields()
    feed = _owned(fields, 'multi_community_id')
    if not isinstance(fields.get('follow'), bool):
        raise Exception('invalid_request')
    post_feed_follow(arguments.auth(), {'feed_id': feed.id, 'follow': fields['follow']})
    return _response(_feed(arguments.auth(), {'id': feed.id}), authorise_api_user(arguments.auth()))
