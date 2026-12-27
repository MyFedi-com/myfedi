"""Posts in Lemmy 1.0's API: reading, listing, writing, voting, saving, hiding and moderating them, and the person's own
lists of what they saved, liked, read and hid. Each is over v3's functions or alpha's handlers, so a listing is what
alpha's is for the same person; the lists of what they read and hid are app.reads.inbox's."""
from flask import request
from marshmallow import EXCLUDE

from app.api.alpha.schema import CommunityModerationNsfwRequest, DeletePostRequest, ListCommentsRequest, \
    ListPostsRequest, MarkPostAsReadRequest, PostSetFlairRequest, SavePostRequest, SubscribePostRequest
from app.api.alpha.utils.community import post_community_moderate_post_nsfw
from app.api.alpha.utils.feed import get_feed
from app.api.alpha.utils.post import a_visible_post, get_post_list, post_post_delete, post_post_like, \
    post_post_mark_as_read, put_post_save, put_post_set_flair, put_post_subscribe
from app.api.alpha.utils.reply import get_reply_list
from app.api.alpha.utils.user import get_user
from app.api.alpha.views import post_view
from app.lemmy import arguments
from app.lemmy.actions import post_created, post_edited, posts_hidden
from app.lemmy.posts import asked_post
from app.lemmy.settings import link_metadata
from app.lemmy.v4 import bp, names, paging, shapes
from app.lemmy.v4.answers import answer, success
from app.reads import inbox as reads_inbox
from app.reads import post as reads_post
from app.reads.viewer import Restrictions
from app.models import ThreadMute
from app.shared.post import mute_thread
from app.utils import authorise_api_user

DEFAULT_LIMIT = 20
MAX_MARKED = 50
CONTENT_TYPES = ('all', 'posts', 'comments')


def integer_field(fields: dict, name: str) -> int:
    """A required integer field; raises invalid_request for one missing or of another type, true and false included."""
    value = fields.get(name)
    if not isinstance(value, int) or isinstance(value, bool):
        raise Exception('invalid_request')
    return value


def _flag(name: str) -> bool:
    """Whether the query sets the flag `name`."""
    return request.args.get(name) == 'true'


def _person_id(auth: str | None, given: dict):
    """The person `creator_id` names, or else `creator_username` (alpha's lookup by name, its refusals)."""
    if given.get('creator_id'):
        return given['creator_id']
    return get_user(auth, {'username': given['creator_username']})['person_view']['person']['id']


def _post_response(alpha: dict):
    """PostResponse, from alpha's."""
    return answer({'post_view': shapes.post_view(alpha['post_view'])})


@bp.route('/post')
def get_post():
    """GetPostResponse: a post by its id, or by one of its comments' (v3's)."""
    return answer(shapes.get_post_response(asked_post()))


@bp.route('/post/list')
def list_posts():
    """PagedResponse<PostView>: GetPosts as alpha's ListPostsRequest, a creator and a multi-community (a feed) found by
    id or name."""
    auth = arguments.auth()
    raw = arguments.query(('community_id', 'community_name', 'creator_id', 'creator_username', 'multi_community_id',
                           'multi_community_name', 'search_term'))
    data = {'sort': names.post_sort(), 'type_': names.chosen(names.LISTINGS, request.args.get('type_')),
            **{key: raw[key] for key in ('community_id', 'community_name') if key in raw}}
    if 'creator_id' in raw or 'creator_username' in raw:
        data['person_id'] = _person_id(auth, raw)
    if 'multi_community_id' in raw or 'multi_community_name' in raw:
        if 'multi_community_id' in raw and not raw['multi_community_id'].isdigit():
            raise Exception('invalid_request')
        given = {'id': int(raw['multi_community_id'])} if 'multi_community_id' in raw else \
            {'name': raw['multi_community_name']}
        data['feed_id'] = get_feed(auth, given)['id']
    if 'search_term' in raw:
        data['q'] = raw['search_term']
    if _flag('show_nsfw'):
        data['nsfw'] = 'Include'
    data = ListPostsRequest().load({key: value for key, value in data.items() if value is not None},
                                   unknown=EXCLUDE)
    alpha = get_post_list(auth, {**data, **paging.arguments(DEFAULT_LIMIT)})
    return answer(paging.paged([shapes.post_view(view) for view in alpha['posts']], alpha['next_page'] is not None))


@bp.route('/post', methods=['POST'])
def create_post():
    """A new post, in alpha's rate limit bucket."""
    return _post_response(post_created())


@bp.route('/post', methods=['PUT'])
def edit_post():
    """An author's edit of their post."""
    return _post_response(post_edited())


@bp.route('/post', methods=['DELETE'])
def delete_post():
    """An author deletes their post, or restores it."""
    return _post_response(post_post_delete(arguments.auth(), arguments.body(DeletePostRequest)))


def vote_score(fields: dict) -> int:
    """Lemmy 1.0's vote, `is_upvote` (none withdraws it), as alpha's score."""
    vote = fields.get('is_upvote')
    if vote is not None and not isinstance(vote, bool):
        raise Exception('invalid_request')
    return 0 if vote is None else (1 if vote else -1)


@bp.route('/post/like', methods=['POST'])
def like_post():
    """Votes on a post, or takes the vote back."""
    fields = arguments.fields()
    data = {'post_id': integer_field(fields, 'post_id'), 'score': vote_score(fields)}
    return _post_response(post_post_like(arguments.auth(), data))


@bp.route('/post/save', methods=['PUT'])
def save_post():
    """Saves a post, or unsaves it."""
    return _post_response(put_post_save(arguments.auth(), arguments.body(SavePostRequest)))


def _post_view(post_id: int):
    """PostResponse of a post the person may see (alpha's view), after a write that answers none."""
    post = a_visible_post(post_id, arguments.auth())
    return _post_response({'post_view': post_view(post=post, variant=2, user_id=authorise_api_user(arguments.auth()))})


@bp.route('/post/hide', methods=['POST'])
def hide_post():
    """One post hidden or shown again (v3's, which hides several): PostResponse."""
    fields = arguments.fields()
    post_id = integer_field(fields, 'post_id')
    posts_hidden([post_id], fields.get('hide'))
    return _post_view(post_id)


@bp.route('/post/mark_as_read', methods=['POST'])
def mark_post_read():
    """Marks one post read or unread: PostResponse."""
    data = arguments.body(MarkPostAsReadRequest)
    if 'post_id' not in data:
        raise Exception('invalid_request')
    post_post_mark_as_read(arguments.auth(), {'post_id': data['post_id'], 'read': data['read']})
    return _post_view(data['post_id'])


@bp.route('/post/mark_as_read/many', methods=['POST'])
def mark_posts_read():
    """Several posts read or unread (alpha's: those the person may not see are skipped), at most v3's limit."""
    data = arguments.body(MarkPostAsReadRequest)
    post_ids = data.get('post_ids')
    if not post_ids or len(post_ids) > MAX_MARKED:
        raise Exception('invalid_request')
    return answer(post_post_mark_as_read(arguments.auth(), {'post_ids': post_ids, 'read': data['read']}))


@bp.route('/post/site_metadata')
def site_metadata():
    """The title, description and image of a link, for the post form."""
    return answer({'metadata': link_metadata()})


SUBSCRIBED = {'all_comments': True, 'replies_and_mentions': False}


@bp.route('/post/notifications', methods=['PUT'])
def post_notifications():
    """Lemmy's PostNotificationsMode: `mute` mutes the post's thread; the others subscribe to the post or unsubscribe,
    with any mute lifted."""
    fields = arguments.fields()
    mode = fields.get('mode')
    if mode != 'mute' and mode not in SUBSCRIBED:
        raise Exception('invalid_request')
    post = a_visible_post(integer_field(fields, 'post_id'), arguments.auth())
    user_id = authorise_api_user(arguments.auth())
    if mode == 'mute':
        mute_thread(user_id, post, True)
        return success()
    was_muted = ThreadMute.muted(user_id, post.id)
    mute_thread(user_id, post, False)
    data = SubscribePostRequest().load({'post_id': post.id, 'subscribe': SUBSCRIBED[mode]})
    try:
        put_post_subscribe(arguments.auth(), data)
    except Exception:
        if not was_muted:  # lifting the mute was the change asked; alpha refuses a subscription already as asked
            raise
    return success()


@bp.route('/post/mod_edit', methods=['PUT'])
def mod_edit_post():
    """A moderator's edit (ModEditPost): its NSFW mark by alpha's moderator handler, its tags (PieFed's flair) by
    alpha's flair handler, each with its own checks. PostResponse."""
    fields = arguments.fields()
    post_id = integer_field(fields, 'post_id')
    if 'nsfw' not in fields and 'tags' not in fields:
        raise Exception('invalid_request')
    if 'nsfw' in fields:
        data = CommunityModerationNsfwRequest().load({'post_id': post_id, 'nsfw_status': fields['nsfw']})
        post_community_moderate_post_nsfw(arguments.auth(), data)
    if 'tags' in fields:
        data = PostSetFlairRequest().load({'post_id': post_id, 'flair_id_list': fields['tags']})
        put_post_set_flair(arguments.auth(), data)
    return _post_view(post_id)


def _content(listed: dict) -> dict:
    """PagedResponse<PostCommentCombinedView> of the person's own posts or comments `listed` names (alpha's
    saved_only or liked_only), by the query's type_: both merge a page of each, newest first."""
    content = request.args.get('type_') or 'all'
    if content not in CONTENT_TYPES:
        raise Exception('invalid_request')
    authorise_api_user(arguments.auth())
    query = {**listed, **paging.arguments(DEFAULT_LIMIT)}
    items, more = [], False
    if content in ('all', 'posts'):
        alpha = get_post_list(arguments.auth(), ListPostsRequest().load({**query, 'sort': 'New'}, unknown=EXCLUDE))
        items += [{'type_': 'post', **shapes.post_view(view)} for view in alpha['posts']]
        more = alpha['next_page'] is not None
    if content in ('all', 'comments'):
        alpha = get_reply_list(arguments.auth(), ListCommentsRequest().load({**query, 'sort': 'New'},
                                                                            unknown=EXCLUDE))
        items += [{'type_': 'comment', **shapes.comment_view(view)} for view in alpha['comments']]
        more = more or alpha['next_page'] is not None
    items.sort(key=lambda item: item['comment' if item['type_'] == 'comment' else 'post']['published_at'],
               reverse=True)
    return paging.paged(items, more)


@bp.route('/account/saved')
def list_saved():
    """The posts and comments the person saved."""
    return answer(_content({'saved_only': True}))


@bp.route('/account/liked')
def list_liked():
    """What the person upvoted (alpha's liked_only): PieFed lists no downvotes, so `disliked_only` is refused and
    `all` is the upvoted."""
    if request.args.get('like_type') == 'disliked_only':
        authorise_api_user(arguments.auth())
        raise Exception('not_supported')
    if request.args.get('like_type') not in (None, '', 'all', 'liked_only'):
        raise Exception('invalid_request')
    return answer(_content({'liked_only': True}))


def _own_posts(query):
    """PagedResponse<PostView> of the person's read or hidden posts, as alpha's view; one they may no longer read, such
    as a private community's they left, is skipped."""
    user_id = authorise_api_user(arguments.auth())
    page, limit = paging.page(), paging.limit(DEFAULT_LIMIT)
    rows = query(user_id).limit(limit + 1).offset((page - 1) * limit).all()
    restrictions, items = Restrictions(user_id), []
    for post in rows[:limit]:
        try:
            reads_post.refuse_unreadable_post(post, user_id, restrictions)
        except Exception:   # a private community's post they no longer belong to
            continue
        items.append(shapes.post_view(post_view(post=post, variant=2, user_id=user_id)))
    return answer(paging.paged(items, len(rows) > limit))


@bp.route('/account/read')
def list_read():
    """The posts the person has read."""
    return _own_posts(reads_inbox.read_posts_of)


@bp.route('/account/hidden')
def list_hidden():
    """The posts the person hid."""
    return _own_posts(reads_inbox.hidden_posts_of)
