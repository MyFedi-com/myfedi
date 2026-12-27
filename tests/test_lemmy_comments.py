"""Comments in Lemmy's API for the Jerboa app. A post's thread comes with Lemmy 0.19.11's names. One asked for by depth
alone, as Jerboa asks, comes whole up to Lemmy's cap, and otherwise it comes in pages. A comment the viewer
may not see stays in its place as an empty stub.
"""
import uuid

import pytest

from app import cache, db
from app.constants import VISIBILITY_FOLLOWERS
from app.lemmy import comments as lemmy_comments
from app.models import CommunityMember
from tests import lemmy_app_contract as contract
from tests.factories import make_community, make_post, make_post_reply, make_user
from tests.test_api_reply_list import a_child


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """A signed-in local person and someone else's post."""
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    cache.clear()
    person, author = make_user(None, 'lemmycomments', local=True), make_user(None, 'lemmycommenter', local=True)
    community = make_community('lemmycomments')
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex[:10]}')
    db.session.commit()
    return {'person': person, 'author': author, 'post': post, 'client': app.test_client(), 'flask': app,
            'headers': {'Authorization': f'Bearer {person.encode_jwt_token()}'}}


def _top(world, body='top'):
    """Add a comment by the post's author at the top level."""
    reply = make_post_reply(world['post'], world['author'], body=body)
    reply.path, reply.depth = [0, reply.id], 0
    db.session.commit()
    return reply


def _thread(world, **args):
    """The post's comments as the signed-in person gets them, checked against Lemmy's model."""
    response = world['client'].get('/api/v3/comment/list', headers=world['headers'],
                                   query_string={'post_id': world['post'].id, 'type_': 'All', **args})
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.get_json()
    assert (found := contract.problems(body, 'GetCommentsResponse')) == [], found
    return body['comments']


def test_a_thread_decodes_with_lemmys_names(world):
    top = _top(world, 'Hello')
    child = a_child(top, world['person'], 'Hi back')
    views = {view['comment']['id']: view for view in _thread(world, max_depth=6, sort='Old')}
    assert views[top.id]['comment']['content'] == 'Hello' and views[top.id]['creator']['name'] == 'lemmycommenter'
    assert views[child.id]['comment']['path'] == f'0.{top.id}.{child.id}'
    assert views[child.id]['comment']['creator_id'] == world['person'].id
    assert views[child.id]['post']['id'] == world['post'].id


@pytest.mark.parametrize('sort', ['Hot', 'Top', 'New', 'Old', 'Controversial'])
def test_each_of_lemmys_comment_sorts_is_taken(world, sort):
    _top(world)
    assert len(_thread(world, sort=sort, max_depth=6)) == 1


def test_a_thread_asked_by_depth_alone_is_all_of_it_up_to_lemmys_cap(world, monkeypatch):
    monkeypatch.setitem(world['flask'].config, 'PAGE_LENGTH', 2)
    for number in range(5):
        _top(world, f'comment {number}')
    assert len(_thread(world, max_depth=6)) == 5
    monkeypatch.setattr(lemmy_comments, 'WHOLE_THREAD', 3)
    assert len(_thread(world, max_depth=6)) == 3


def test_a_page_asked_for_is_that_page(world):
    for number in range(3):
        _top(world, f'comment {number}')
    assert len(_thread(world, max_depth=6, limit=2, page=1)) == 2
    assert len(_thread(world, limit=2, page=2)) == 1


def test_a_comment_the_viewer_may_not_see_is_a_stub_that_still_decodes(world):
    hidden = _top(world, 'only for followers')
    hidden.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    stub = next(view for view in _thread(world, max_depth=6) if view['comment']['id'] == hidden.id)
    assert stub['comment']['content'] == '' and stub['creator']['name'] == ''


def test_a_sort_that_is_no_sort_is_refused(world):
    response = world['client'].get('/api/v3/comment/list', query_string={'post_id': world['post'].id, 'sort': 'Best'})
    assert response.status_code == 400 and set(response.get_json()) == {'error'}


def test_one_comment_is_lemmys_and_hidden_from_who_may_not_see_it(world):
    reply = _top(world)
    response = world['client'].get('/api/v3/comment', query_string={'id': reply.id}, headers=world['headers'])
    assert response.status_code == 200 and contract.problems(response.get_json(), 'CommentResponse') == []
    assert response.get_json()['comment_view']['comment']['content'] == 'top'
    reply.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    hidden = world['client'].get('/api/v3/comment', query_string={'id': reply.id}, headers=world['headers'])
    assert hidden.status_code == 404 and hidden.get_json() == {'error': 'not_found'}
    assert world['client'].get('/api/v3/comment', headers=world['headers']).status_code == 400


def test_a_moderator_distinguishes_their_own_comment(world):
    db.session.add(CommunityMember(user_id=world['author'].id, community_id=world['post'].community_id,
                                   is_moderator=True))
    reply = _top(world)
    theirs = {'Authorization': f"Bearer {world['author'].encode_jwt_token()}"}
    response = world['client'].post('/api/v3/comment/distinguish', json={'comment_id': reply.id,
                                                                         'distinguished': True}, headers=theirs)
    assert response.status_code == 200 and contract.problems(response.get_json(), 'CommentResponse') == []
    assert response.get_json()['comment_view']['comment']['distinguished'] is True and reply.distinguished
    refused = world['client'].post('/api/v3/comment/distinguish', json={'comment_id': reply.id,
                                                                        'distinguished': False},
                                   headers=world['headers'])
    assert refused.status_code == 400 and reply.distinguished
