"""Comments in Lemmy's API: a post's thread, or a comment's, over alpha's listing, so what a person sees is what alpha
shows them, a comment they may not see a stub in its place; one comment; a moderator's distinguishing of their own
comment; and the list of a comment's votes."""
from flask import current_app, jsonify, request
from marshmallow import EXCLUDE

from app.api.alpha.schema import GetCommentRequest, ListCommentLikesRequest, ListCommentsRequest, \
    MarkCommentAsDistinguishedRequest
from app.api.alpha.utils.reply import get_reply, get_reply_like_list, get_reply_list, post_reply_distinguish
from app.lemmy import arguments, bp, shapes

LISTED = ('type_', 'sort', 'max_depth', 'page', 'limit', 'community_id', 'post_id', 'parent_id', 'saved_only',
          'liked_only')
# Jerboa asks for a thread by depth with no limit, and Lemmy answers up to 300 comments. Alpha's pages are PAGE_LENGTH
# long, so a thread is read a page at a time, to at most this many.
WHOLE_THREAD = 300


@bp.route('/api/v3/comment/list')
def comment_list():
    """A thread or a list of comments."""
    raw = {name: request.args[name] for name in LISTED if request.args.get(name) not in (None, '')}
    data = ListCommentsRequest().load(raw, unknown=EXCLUDE)
    return jsonify(comments=[shapes.comment_view(view) for view in listed_comments(data)[0]])


def listed_comments(data: dict) -> tuple[list, str | None]:
    """Alpha's comments for its ListCommentsRequest `data`, and alpha's next page (v3's and v4's). A thread asked for by
    depth with no limit and no page, as Jerboa asks, is read a page at a time to at most WHOLE_THREAD, with no next
    page."""
    if 'max_depth' not in data or 'limit' in data or 'page' in data:
        alpha = get_reply_list(arguments.auth(), data)
        return alpha['comments'], alpha['next_page']
    page_length, comments, page = current_app.config['PAGE_LENGTH'], [], 1
    while True:
        alpha = get_reply_list(arguments.auth(), {**data, 'limit': page_length, 'page': page})
        comments += alpha['comments']
        if alpha['next_page'] is None or len(comments) >= WHOLE_THREAD:
            break
        page += 1
    return comments[:WHOLE_THREAD], None


@bp.route('/api/v3/comment')
def one_comment():
    """CommentResponse: one comment, which alpha refuses as not found to a person who may not see it."""
    data = GetCommentRequest().load(arguments.query(('id',)), unknown=EXCLUDE)
    return jsonify(comment_view=shapes.comment_view(get_reply(arguments.auth(), data)['comment_view']),
                   recipient_ids=[])


@bp.route('/api/v3/comment/distinguish', methods=['POST'])
def distinguish_comment():
    """A moderator marks their own comment as the moderators' word (alpha's: only the author, and only one who
    moderates the community)."""
    data = arguments.body(MarkCommentAsDistinguishedRequest, {'comment_id': 'comment_reply_id'})
    return jsonify(comment_view=shapes.comment_view(post_reply_distinguish(arguments.auth(), data)['comment_view']),
                   recipient_ids=[])


@bp.route('/api/v3/comment/like/list')
def comment_votes():
    """ListCommentLikesResponse: who voted on a comment, for its community's moderators (alpha's check)."""
    data = ListCommentLikesRequest().load(arguments.query(('comment_id', 'page', 'limit')), unknown=EXCLUDE)
    alpha = get_reply_like_list(arguments.auth(), data)
    return jsonify(comment_likes=[shapes.vote_view(vote) for vote in alpha['comment_likes']])
