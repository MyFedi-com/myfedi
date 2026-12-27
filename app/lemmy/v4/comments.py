"""Comments in Lemmy 1.0's API: one comment, a thread or a list of comments, in full or slim, and commenting, editing,
deleting, voting, saving, distinguishing and locking, each over v3's functions (app.lemmy.comments, app.lemmy.actions)
or alpha's handlers, so what a person sees is what alpha shows them and every write goes through app/shared."""
from flask import request
from marshmallow import EXCLUDE

from app.api.alpha.schema import DeleteCommentRequest, EditCommentRequest, GetCommentRequest, ListCommentsRequest, \
    LockCommentRequest, MarkCommentAsDistinguishedRequest, SaveCommentRequest
from app.api.alpha.utils.community import get_community
from app.api.alpha.utils.reply import get_reply, post_reply_delete, post_reply_distinguish, post_reply_like, \
    post_reply_lock, put_reply, put_reply_save
from app.api.alpha.utils.user import get_user
from app.lemmy import arguments
from app.lemmy.actions import COMMENT_NAMES, comment_created
from app.lemmy.comments import listed_comments
from app.lemmy.v4 import bp, names, paging, shapes
from app.lemmy.v4.answers import answer
from app.lemmy.v4.posts import integer_field, vote_score

LISTED = ('post_id', 'parent_id', 'max_depth', 'community_id', 'community_name', 'creator_id', 'creator_username')


def _comment_response(alpha: dict):
    """CommentResponse: Lemmy 1.0's carries the comment's view alone."""
    return answer({'comment_view': shapes.comment_view(alpha['comment_view'])})


def _listed() -> tuple[list, bool]:
    """Alpha's comments for GetComments, and whether a page follows. A thread asked for by depth with no cursor and no
    limit is v3's whole thread. A community name is looked up first, as alpha's comment list takes an id only."""
    raw = arguments.query(LISTED)
    data = {key: raw[key] for key in ('post_id', 'parent_id', 'max_depth', 'community_id') if key in raw}
    if 'community_name' in raw:
        data['community_id'] = community_named(raw['community_name'])
    if 'creator_id' in raw:
        data['person_id'] = raw['creator_id']
    elif 'creator_username' in raw:
        data['person_id'] = get_user(arguments.auth(), {'username': raw['creator_username']})['person_view'][
            'person']['id']
    data['sort'] = names.chosen(names.COMMENT_SORTS, request.args.get('sort'))
    data['type_'] = names.chosen(names.LISTINGS, request.args.get('type_'))
    if request.args.get('page_cursor'):
        data['page'] = paging.page()
    limit = paging.limit()
    if limit is not None:
        data['limit'] = limit
    data = ListCommentsRequest().load({key: value for key, value in data.items() if value is not None},
                                      unknown=EXCLUDE)
    comments, alpha_next = listed_comments(data)
    return comments, alpha_next is not None


def community_named(name: str) -> int:
    """The id of the community `name` names, by alpha's lookup (one hidden here, or nobody's, is not found)."""
    return get_community(arguments.auth(), {'name': name})['community_view']['community']['id']


@bp.route('/comment')
def get_comment():
    """One comment, which alpha refuses as not found to a person who may not see it."""
    data = GetCommentRequest().load(arguments.query(('id',)), unknown=EXCLUDE)
    return _comment_response(get_reply(arguments.auth(), data))


@bp.route('/comment/list')
def list_comments():
    """A thread or a list of comments, in full."""
    comments, more = _listed()
    return answer(paging.paged([shapes.comment_view(view) for view in comments], more))


@bp.route('/comment/list/slim')
def list_comments_slim():
    """The same list without each comment's post and community."""
    comments, more = _listed()
    return answer(paging.paged([shapes.comment_slim_view(view) for view in comments], more))


@bp.route('/comment', methods=['POST'])
def create_comment():
    """A new comment, in alpha's rate limit bucket."""
    return _comment_response(comment_created())


@bp.route('/comment', methods=['PUT'])
def edit_comment():
    """An author's edit of their comment."""
    return _comment_response(put_reply(arguments.auth(), arguments.body(EditCommentRequest, COMMENT_NAMES)))


@bp.route('/comment', methods=['DELETE'])
def delete_comment():
    """An author deletes their comment, or restores it."""
    return _comment_response(post_reply_delete(arguments.auth(), arguments.body(DeleteCommentRequest)))


@bp.route('/comment/like', methods=['POST'])
def like_comment():
    """Votes on a comment, or takes the vote back."""
    fields = arguments.fields()
    data = {'comment_id': integer_field(fields, 'comment_id'), 'score': vote_score(fields)}
    return _comment_response(post_reply_like(arguments.auth(), data))


@bp.route('/comment/save', methods=['PUT'])
def save_comment():
    """Saves a comment, or unsaves it."""
    return _comment_response(put_reply_save(arguments.auth(), arguments.body(SaveCommentRequest)))


@bp.route('/comment/distinguish', methods=['POST'])
def distinguish_comment():
    """A moderator marks their own comment as the moderators' word (alpha's checks)."""
    data = arguments.body(MarkCommentAsDistinguishedRequest, {'comment_id': 'comment_reply_id'})
    return _comment_response(post_reply_distinguish(arguments.auth(), data))


@bp.route('/comment/lock', methods=['POST'])
def lock_comment():
    """A comment locked against replies by alpha's handler (a moderator's): PieFed keeps no reason for it. A moderator
    who may not see the comment gets its acknowledgement, alpha's."""
    return _comment_response(post_reply_lock(arguments.auth(), arguments.body(LockCommentRequest)))
