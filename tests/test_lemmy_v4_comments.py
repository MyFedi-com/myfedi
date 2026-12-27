"""Comments in Lemmy 1.0's API: one comment, a thread in full or slim, by cursor or whole by depth, and commenting,
editing, deleting, voting, saving, distinguishing and locking. Each answers in lemmy-js-client 1.0's type.
"""
import uuid

import pytest

from app import db
from app.constants import VISIBILITY_FOLLOWERS
from app.models import PostReply
from tests.factories import a_keypair, make_community, make_community_member, make_post, make_post_reply, make_user
from tests.lemmy_v4_client import bearer, call, refused


@pytest.fixture
def world(lemmy_v4):
    """The shared world, whose person may comment, with a post by someone else."""
    author = make_user(None, 'lemmyfourcommenter', local=True)
    author.profile_comments = True  # or their comments would not be listed by creator
    lemmy_v4['person'].private_key, lemmy_v4['person'].public_key = a_keypair()  # a local account needs keys to comment
    community = make_community('lemmyfourcomments')
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex[:10]}')
    db.session.commit()
    return {**lemmy_v4, 'author': author, 'community': community, 'post': post}


def _top(world, body='top', author=None):
    """Add a comment at the top level, by the post's author unless `author` is given."""
    reply = make_post_reply(world['post'], author or world['author'], body=body)
    reply.path, reply.depth = [0, reply.id], 0
    db.session.commit()
    return reply


def _thread(world, model='PagedResponse<CommentView>', path='/comment/list', **query):
    """The post's comments as the signed-in person gets them."""
    return call(world, 'get', path, {'post_id': world['post'].id, **query}, model)


def test_one_comment(world):
    reply = _top(world, 'Hello')
    body = call(world, 'get', '/comment', {'id': reply.id}, 'CommentResponse')
    assert body['comment_view']['comment']['content'] == 'Hello' and body['comment_view']['post']['id'] == \
        world['post'].id
    assert refused(world, 'get', '/comment', {'id': 999999}, status=404) == 'not_found'


def test_a_thread_whole_by_depth_or_by_cursor(world):
    for index in range(3):
        _top(world, f'C{index}')
    assert len(_thread(world, max_depth=6, sort='old')['items']) == 3
    first = _thread(world, sort='old', limit=2)
    assert [view['comment']['content'] for view in first['items']] == ['C0', 'C1'] and first['next_page'] == '2'
    rest = _thread(world, sort='old', limit=2, page_cursor='2')
    assert [view['comment']['content'] for view in rest['items']] == ['C2'] and rest['prev_page'] == '1'
    slim = _thread(world, 'PagedResponse<CommentSlimView>', '/comment/list/slim', sort='new')
    assert [view['comment']['content'] for view in slim['items']] == ['C2', 'C1', 'C0']
    assert refused(world, 'get', '/comment/list', {'sort': 'sideways'}) == 'invalid_request'


def test_a_creator_and_a_community_narrow_the_list(world):
    _top(world, 'Theirs'), _top(world, 'Mine', world['person'])
    query = {'community_name': 'lemmyfourcomments', 'type_': 'all', 'sort': 'new'}
    assert [view['comment']['content'] for view in call(world, 'get', '/comment/list', {
        **query, 'creator_id': world['author'].id}, 'PagedResponse<CommentView>')['items']] == ['Theirs']
    assert [view['comment']['content'] for view in call(world, 'get', '/comment/list', {
        **query, 'creator_username': 'lemmyfour'}, 'PagedResponse<CommentView>')['items']] == ['Mine']


def test_a_comment_the_viewer_may_not_see_is_a_stub(world):
    hidden = _top(world, 'Secret')
    hidden.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    view = _thread(world, max_depth=6)['items'][0]
    assert view['comment']['id'] == hidden.id and view['comment']['content'] == ''


def test_a_comment_is_made_edited_deleted_voted_and_saved(world):
    body = call(world, 'post', '/comment', {'content': 'Mine', 'post_id': world['post'].id}, 'CommentResponse')
    comment_id = body['comment_view']['comment']['id']
    body = call(world, 'put', '/comment', {'comment_id': comment_id, 'content': 'Edited'}, 'CommentResponse')
    assert body['comment_view']['comment']['content'] == 'Edited'
    other = _top(world)
    body = call(world, 'post', '/comment/like', {'comment_id': other.id, 'is_upvote': False}, 'CommentResponse')
    assert body['comment_view']['comment_actions']['vote_is_upvote'] is False
    body = call(world, 'put', '/comment/save', {'comment_id': other.id, 'save': True}, 'CommentResponse')
    assert body['comment_view']['comment_actions']['saved_at']
    body = call(world, 'delete', '/comment', {'comment_id': comment_id, 'deleted': True}, 'CommentResponse')
    assert body['comment_view']['comment']['deleted'] is True
    assert refused(world, 'post', '/comment/like', {'comment_id': other.id, 'is_upvote': 1}) == 'invalid_request'


def test_a_moderator_distinguishes_and_locks(world):
    make_community_member(world['person'], world['community'], is_moderator=True)
    mine = _top(world, 'Mod word', world['person'])
    body = call(world, 'post', '/comment/distinguish', {'comment_id': mine.id, 'distinguished': True},
                'CommentResponse')
    assert body['comment_view']['comment']['distinguished'] is True
    body = call(world, 'post', '/comment/lock', {'comment_id': mine.id, 'locked': True, 'reason': 'enough'},
                'CommentResponse')
    assert body['comment_view']['comment']['locked'] is True and db.session.get(PostReply, mine.id).replies_enabled \
        is False
    stranger = make_user(None, 'lemmyfourstrangerc', local=True)
    response = world['client'].post('/api/v4/comment/lock', json={'comment_id': mine.id, 'locked': False,
                                                                   'reason': ''}, headers=bearer(stranger))
    assert response.status_code in (400, 401) and set(response.get_json()) <= {'error', 'message'}
    assert db.session.get(PostReply, mine.id).replies_enabled is False
