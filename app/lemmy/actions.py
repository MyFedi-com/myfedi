"""What a member does in Lemmy's API: post, vote, comment, save, mark read, hide, report, follow and block. Each takes
Lemmy's body under alpha's names, loads it with alpha's own request schema, so a mistyped field is refused as alpha
refuses it, and calls alpha's handler, so every write goes through app/shared with its federation, notifications, limits
and checks. Creating uses alpha's own rate limit scope, so a person has one bucket whichever API they post by."""
from flask import jsonify, request

from app.extensions import limiter
from app.api.alpha.routes import COMMENT_LIMIT, COMMENT_SCOPE, POST_LIMIT, POST_SCOPE
from app.trusted_request import is_trusted_request
from app.api.alpha.schema import BlockCommunityRequest, CreateCommentRequest, CreatePostRequest, \
    DeleteCommentRequest, DeletePostRequest, EditCommentRequest, EditPostRequest, FollowCommunityRequest, \
    LikeCommentRequest, LikePostRequest, MarkPostAsReadRequest, ReportCommentRequest, ReportPostRequest, \
    SaveCommentRequest, SavePostRequest, UserBlockRequest
from app.api.alpha.utils.community import post_community_block, post_community_follow
from app.api.alpha.utils.post import a_visible_post, post_post, post_post_delete, post_post_like, \
    post_post_mark_as_read, post_post_report, put_post, put_post_save
from app.api.alpha.utils.reply import post_reply, post_reply_delete, post_reply_like, post_reply_report, put_reply, \
    put_reply_save
from app.api.alpha.utils.user import post_user_block
from app.constants import SRC_API
from app.lemmy import arguments, bp, pictrs, shapes
from app.shared import post as shared_post

COMMENT_NAMES = {'content': 'body'}
POST_NAMES = {'name': 'title'}
MAX_POSTS = 50


def _post_response(alpha: dict):
    """PostResponse, from alpha's."""
    return jsonify(post_view=shapes.post_view(alpha['post_view']))


def _comment_response(alpha: dict):
    """CommentResponse: Lemmy names whom the comment notified; Jerboa reads nothing of it."""
    return jsonify(comment_view=shapes.comment_view(alpha['comment_view']), recipient_ids=[])


@bp.route('/api/v3/post/like', methods=['POST'])
def like_post():
    """Votes on a post, or takes the vote back."""
    return _post_response(post_post_like(arguments.auth(), arguments.body(LikePostRequest)))


def post_created() -> dict:
    """A post made by alpha's handler in alpha's bucket from Lemmy's CreatePost (v3's and v4's): alpha's PostResponse.
    Lemmy's honeypot is a field a person's form leaves empty and a spam bot fills: one filled is refused."""
    if (request.get_json(silent=True) or {}).get('honeypot'):
        raise Exception('honeypot_failed')
    data = arguments.body(CreatePostRequest, POST_NAMES)
    if 'url' in data:
        data['url'] = pictrs.stored_url(data['url'])
    with limiter.shared_limit(POST_LIMIT, scope=POST_SCOPE, exempt_when=is_trusted_request):
        return post_post(arguments.auth(), data)


@bp.route('/api/v3/post', methods=['POST'])
def create_post():
    """Lemmy's new post."""
    return _post_response(post_created())


def post_edited() -> dict:
    """A post edited by alpha's handler from Lemmy's EditPost (v3's and v4's): alpha's PostResponse."""
    data = arguments.body(EditPostRequest, POST_NAMES)
    if 'url' in data:
        data['url'] = pictrs.stored_url(data['url'])
    return put_post(arguments.auth(), data)


@bp.route('/api/v3/post', methods=['PUT'])
def edit_post():
    """Lemmy's edit of a post."""
    return _post_response(post_edited())


@bp.route('/api/v3/post/save', methods=['PUT'])
def save_post():
    """Saves a post, or unsaves it."""
    return _post_response(put_post_save(arguments.auth(), arguments.body(SavePostRequest)))


@bp.route('/api/v3/post/delete', methods=['POST'])
def delete_post():
    """An author deletes their post, or restores it."""
    return _post_response(post_post_delete(arguments.auth(), arguments.body(DeletePostRequest)))


@bp.route('/api/v3/post/mark_as_read', methods=['POST'])
def mark_posts_read():
    """Marks posts read or unread."""
    return jsonify(success=post_post_mark_as_read(arguments.auth(), arguments.body(MarkPostAsReadRequest))['success'])


@bp.route('/api/v3/post/hide', methods=['POST'])
def hide_posts():
    """Lemmy hides several posts at once ({post_ids, hide}). The answer carries no post view, so none is rendered."""
    fields = request.get_json(silent=True)
    fields = fields if isinstance(fields, dict) else {}
    posts_hidden(fields.get('post_ids'), fields.get('hide'))
    return jsonify(success=True)


def posts_hidden(post_ids, hide) -> None:
    """Hides posts or shows them again, for v3 (several) and v4 (one): at most MAX_POSTS, each one the person may see,
    through the shared hide."""
    if not isinstance(post_ids, list) or not 0 < len(post_ids) <= MAX_POSTS or not isinstance(hide, bool) \
            or not all(isinstance(post_id, int) and not isinstance(post_id, bool) for post_id in post_ids):
        raise Exception('invalid_request')
    for post_id in post_ids:
        shared_post.hide_post(a_visible_post(post_id, arguments.auth()).id, hide, SRC_API, arguments.auth())


def comment_created() -> dict:
    """A comment made by alpha's handler in alpha's bucket from Lemmy's CreateComment (v3's and v4's)."""
    data = arguments.body(CreateCommentRequest, COMMENT_NAMES)
    with limiter.shared_limit(COMMENT_LIMIT, scope=COMMENT_SCOPE, exempt_when=is_trusted_request):
        return post_reply(arguments.auth(), data)


@bp.route('/api/v3/comment', methods=['POST'])
def create_comment():
    """Lemmy's new comment."""
    return _comment_response(comment_created())


@bp.route('/api/v3/comment', methods=['PUT'])
def edit_comment():
    """Lemmy's edit of a comment."""
    return _comment_response(put_reply(arguments.auth(), arguments.body(EditCommentRequest, COMMENT_NAMES)))


@bp.route('/api/v3/comment/delete', methods=['POST'])
def delete_comment():
    """An author deletes their comment, or restores it."""
    return _comment_response(post_reply_delete(arguments.auth(), arguments.body(DeleteCommentRequest)))


@bp.route('/api/v3/comment/like', methods=['POST'])
def like_comment():
    """Votes on a comment, or takes the vote back."""
    return _comment_response(post_reply_like(arguments.auth(), arguments.body(LikeCommentRequest)))


@bp.route('/api/v3/comment/save', methods=['PUT'])
def save_comment():
    """Saves a comment, or unsaves it."""
    return _comment_response(put_reply_save(arguments.auth(), arguments.body(SaveCommentRequest)))


@bp.route('/api/v3/post/report', methods=['POST'])
def report_post():
    """Reports a post to its moderators."""
    alpha = post_post_report(arguments.auth(), arguments.body(ReportPostRequest))
    return jsonify(post_report_view=shapes.post_report_view(alpha['post_report_view']))


@bp.route('/api/v3/comment/report', methods=['POST'])
def report_comment():
    """Reports a comment to its moderators."""
    alpha = post_reply_report(arguments.auth(), arguments.body(ReportCommentRequest))
    return jsonify(comment_report_view=shapes.comment_report_view(alpha['comment_report_view']))


@bp.route('/api/v3/community/follow', methods=['POST'])
def follow_community():
    """Joins a community, or leaves it."""
    alpha = post_community_follow(arguments.auth(), arguments.body(FollowCommunityRequest))
    return jsonify(community_view=shapes.community_view(alpha['community_view']), discussion_languages=[])


@bp.route('/api/v3/community/block', methods=['POST'])
def block_community():
    """Blocks a community, or unblocks it."""
    alpha = post_community_block(arguments.auth(), arguments.body(BlockCommunityRequest))
    return jsonify(community_view=shapes.community_view(alpha['community_view']), blocked=alpha['blocked'])


@bp.route('/api/v3/user/block', methods=['POST'])
def block_person():
    """Blocks a person, or unblocks them."""
    alpha = post_user_block(arguments.auth(), arguments.body(UserBlockRequest))
    return jsonify(person_view=shapes.person_view(alpha['person_view']), blocked=alpha['blocked'])
