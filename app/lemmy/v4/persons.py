"""People, search, resolving an object and the instances known, in Lemmy 1.0's API: a person, their posts and comments,
the people list, a person's note, search, resolve_object and federated_instances, mostly over alpha's handlers
and v3's resolve. The feeds a person made are read here, only those the reader may see."""
from flask import request
from marshmallow import EXCLUDE

from app.api.alpha.schema import SearchRequest, UserSetNoteRequest
from app.api.alpha.utils.community import get_community
from app.api.alpha.utils.feed import get_feed_list
from app.api.alpha.utils.misc import NOT_FOUND, feed_view_arguments, get_search
from app.api.alpha.utils.site import get_federated_instances
from app.api.alpha.utils.user import get_user, get_user_list, post_user_set_note
from app.api.alpha.views import feed_view
from app.feed_domains import feeds_shown_here_clause
from app.lemmy import arguments
from app.lemmy.site import resolved_object
from app.lemmy.v4 import bp, names, paging, shapes
from app.lemmy.v4.answers import answer, success
from app.lemmy.v4.multi import multi_view
from app.models import Feed
from app.utils import authorise_api_user, feed_readable_by

DEFAULT_LIMIT = 20
CONTENT = {'all': ('posts', 'comments'), 'posts': ('posts',), 'comments': ('comments',)}
PERSON_SORTS = {'new': 'New', 'old': 'Old', 'post_score': 'Top', 'comment_score': 'Top'}
PERSON_LISTINGS = {'all': 'All', 'local': 'Local'}
SEARCHED = {'all': ('Communities', 'Posts', 'Users', 'Comments'), 'comments': ('Comments',), 'posts': ('Posts',),
            'communities': ('Communities',), 'users': ('Users',), 'multi_communities': ()}
FEDERATED = ('all', 'linked', 'allowed', 'blocked')


def _viewer() -> int | None:
    """The signed-in person's id; None for a request without a token."""
    auth = arguments.auth()
    return authorise_api_user(auth) if auth else None


def _person_query() -> dict:
    """The query's person, by `person_id` or `username`, as alpha's get_user takes it."""
    if request.args.get('person_id'):
        if not request.args['person_id'].isdigit():
            raise Exception('invalid_request')
        return {'person_id': int(request.args['person_id'])}
    if request.args.get('username'):
        return {'username': request.args['username']}
    raise Exception('no_id_given')


def created_feeds(person_id: int, viewer: int | None) -> list:
    """MultiCommunityViews of the public feeds the person made that the viewer may read, none hidden here."""
    feeds = Feed.query.filter(Feed.user_id == person_id, Feed.public.is_(True),
                              feeds_shown_here_clause(viewer is not None)).order_by(Feed.id)
    shown = {**feed_view_arguments(viewer), 'variant': 1}
    return [multi_view(feed_view(feed=feed, **shown), viewer) for feed in feeds if feed_readable_by(feed, viewer)]


@bp.route('/person')
def get_person_details():
    """GetPersonDetailsResponse: the person as alpha shows them, the communities they moderate and their feeds."""
    viewer = _viewer()
    alpha = get_user(arguments.auth(), _person_query())
    person_view = shapes.person_view(alpha['person_view'])
    return answer({'person_view': person_view, 'moderates': [shapes.moderator_view(row) for row in alpha['moderates']],
                   'multi_communities_created': created_feeds(person_view['person']['id'], viewer)})


def combined(posts: list, comments: list) -> list:
    """PostCommentCombinedView of alpha's posts and comments, newest first."""
    items = [{'type_': 'post', **shapes.post_view(view)} for view in posts] + \
        [{'type_': 'comment', **shapes.comment_view(view)} for view in comments]
    return sorted(items, key=lambda item: item.get('comment', item['post'])['published_at'], reverse=True)


@bp.route('/person/content')
def person_content():
    """PagedResponse<PostCommentCombinedView>: a page of the person's posts and the same page of their comments,
    merged newest first, as alpha lists them to the viewer."""
    kinds = CONTENT.get(request.args.get('type_') or 'all')
    if kinds is None:
        raise Exception('invalid_request')
    data = {**_person_query(), 'include_content': True, 'sort': 'New', **paging.arguments(DEFAULT_LIMIT)}
    if request.args.get('community_id'):
        if not request.args['community_id'].isdigit():
            raise Exception('invalid_request')
        data['community_id'] = int(request.args['community_id'])
    elif request.args.get('community_name'):
        found = get_community(arguments.auth(), {'name': request.args['community_name']})
        data['community_id'] = found['community_view']['community']['id']
    alpha = get_user(arguments.auth(), data)
    lists = {kind: alpha[kind] if kind in kinds else [] for kind in ('posts', 'comments')}
    more = any(len(lists[kind]) >= data['limit'] for kind in kinds)
    return answer(paging.paged(combined(lists['posts'], lists['comments']), more))


@bp.route('/person/list')
def list_persons():
    """PagedResponse<PersonView>: alpha's people list (the web directory's rules). PieFed lists no community's people."""
    if request.args.get('community_id'):
        raise Exception('not_supported')
    data = {'type_': names.chosen(PERSON_LISTINGS, request.args.get('type_')) or 'All',
            'sort': names.chosen(PERSON_SORTS, request.args.get('sort')) or 'New',
            'q': request.args.get('search_term') or '', **paging.arguments(DEFAULT_LIMIT)}
    alpha = get_user_list(arguments.auth(), data)
    return answer(paging.paged([shapes.person_view(view) for view in alpha['users']], alpha['next_page'] is not None))


@bp.route('/person/note', methods=['POST'])
def note_person():
    """The person's own note on someone (alpha's user note); an empty one removes it."""
    data = arguments.body(UserSetNoteRequest)
    if data['person_id'] == authorise_api_user(arguments.auth()):
        raise Exception('cant_note_yourself')
    post_user_set_note(arguments.auth(), {'person_id': data['person_id'], 'note': data.get('note') or None})
    return success()


def _feeds_matching(term: str) -> list:
    """Alpha's feeds shown here whose name or title has `term`, flattened out of their tree."""
    def flattened(tree):
        return [node for item in tree for node in [item] + flattened(item.get('children', []))]
    feeds = flattened(get_feed_list(arguments.auth(), {'include_communities': False})['feeds'])
    return [feed for feed in feeds if term in feed['name'].lower() or term in (feed['title'] or '').lower()]


def _creator() -> int | None:
    """The id of the person whose posts and comments a search is narrowed to, or None."""
    if request.args.get('creator_id'):
        if not request.args['creator_id'].isdigit():
            raise Exception('invalid_request')
        return int(request.args['creator_id'])
    if request.args.get('creator_username'):
        return get_user(arguments.auth(), {'username': request.args['creator_username']})['person_view']['person']['id']
    return None


@bp.route('/search')
def search_everything():
    """SearchResponse: each kind alpha searches, a page of each; a creator narrows posts and comments."""
    term = (request.args.get('search_term') or '').strip()
    if not term:
        raise Exception('invalid_request')
    kinds = SEARCHED.get(request.args.get('type_') or 'all')
    if kinds is None:
        raise Exception('invalid_request')
    page, limit = paging.page(), paging.limit(DEFAULT_LIMIT)
    listing = names.chosen(names.LISTINGS, request.args.get('listing_type'))
    creator = _creator()
    found = {'comments': [], 'posts': [], 'communities': [], 'users': []}
    for kind in kinds:
        searched = 'Url' if kind == 'Posts' and request.args.get('post_url_only') == 'true' else kind
        raw = {'q': term, 'type_': searched, 'page': page, 'limit': limit, 'listing_type': listing,
               'community_id': request.args.get('community_id') or None,
               'community_name': request.args.get('community_name') or None,
               'nsfw': 'Include' if request.args.get('show_nsfw') == 'true' else None}
        data = SearchRequest().load({key: value for key, value in raw.items() if value is not None}, unknown=EXCLUDE)
        if creator is not None and kind in ('Posts', 'Comments'):
            data['person_id'] = creator
        alpha = get_search(arguments.auth(), data)
        for key in found:
            found[key] += alpha[key]
    feeds = _feeds_matching(term.lower()) if (request.args.get('type_') or 'all') in ('all', 'multi_communities') \
        else []
    viewer = _viewer()
    shown_feeds = feeds[(page - 1) * limit:page * limit]
    more = any(len(found[key]) >= limit for key in found) or len(feeds) > page * limit
    return answer({'comments': [shapes.comment_view(view) for view in found['comments']],
                   'posts': [shapes.post_view(view) for view in found['posts']],
                   'communities': [shapes.community_view(view) for view in found['communities']],
                   'persons': [shapes.person_view(view) for view in found['users']],
                   'multi_communities': [multi_view(feed, viewer) for feed in shown_feeds],
                   **{key: value for key, value in paging.paged([], more).items() if key != 'items'}})


@bp.route('/resolve_object')
def resolve_any_object():
    """ResolveObjectView: the object a URL or handle names, fetched from its server if need be (v3's, alpha's, which
    needs a login); a feed is a multi-community. Nothing found is Lemmy's resolve_object_failed."""
    try:
        alpha = resolved_object()
    except Exception as refusal:
        if str(refusal) == NOT_FOUND:
            raise Exception('resolve_object_failed')
        raise
    if alpha.get('comment'):
        return answer({'type_': 'comment', **shapes.comment_view(alpha['comment'])})
    if alpha.get('post'):
        return answer({'type_': 'post', **shapes.post_view(alpha['post'])})
    if alpha.get('community'):
        return answer({'type_': 'community', **shapes.community_view(alpha['community'])})
    if alpha.get('person'):
        return answer({'type_': 'person', **shapes.person_view(alpha['person'])})
    if alpha.get('feed'):
        return answer({'type_': 'multi_community', **multi_view(alpha['feed'], _viewer())})
    raise Exception('resolve_object_failed')


def _instance(alpha: dict) -> dict:
    """Instance, from alpha's."""
    return {'id': alpha['id'], 'domain': alpha['domain'], 'published_at': alpha['published'],
            'updated_at': alpha.get('updated'), 'software': alpha.get('software'), 'version': alpha.get('version')}


@bp.route('/federated_instances')
def list_federated_instances():
    """PagedResponse<FederatedInstanceView>: alpha's linked, allowed and blocked instances, each marked as it is on
    the allow and block lists, for the kind asked (all of them unless asked), whose domain has `domain_filter`."""
    kind = request.args.get('kind') or 'all'
    if kind not in FEDERATED:
        raise Exception('invalid_request')
    known = get_federated_instances({})['federated_instances']
    allowed = {row['domain']: row for row in known['allowed']}
    blocked = {row['domain']: row for row in known['blocked']}
    rows = {'linked': known['linked'], 'allowed': known['allowed'], 'blocked': known['blocked'],
            'all': list({row['domain']: row for row in known['blocked'] + known['allowed'] + known['linked']}.values())
            }[kind]
    wanted = (request.args.get('domain_filter') or '').lower()
    rows = sorted((row for row in rows if wanted in row['domain'].lower()), key=lambda row: row['domain'])
    page, limit = paging.page(), paging.limit(DEFAULT_LIMIT)
    items = [{'instance': _instance(row),
              'allowed': {'published_at': allowed[row['domain']]['published']} if row['domain'] in allowed else None,
              'blocked': {'published_at': blocked[row['domain']]['published']} if row['domain'] in blocked else None}
             for row in rows[(page - 1) * limit:page * limit]]
    return answer(paging.paged(items, len(rows) > page * limit))
