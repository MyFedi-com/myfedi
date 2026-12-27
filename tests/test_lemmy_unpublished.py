"""A post not yet published (scheduled, a draft, held for review) through the alpha API and Lemmy's /api/v3. It is
there only for its author, its community's moderators and staff who moderate every community, as on its web page.
Nobody else may read it or act on it by guessing its id.
"""
from itertools import count

import pytest

from app import db
from app.constants import POST_STATUS_DRAFT, POST_STATUS_REVIEWING, POST_STATUS_SCHEDULED
from app.models import Post
from tests.factories import grant_permission, make_community, make_community_member, make_post, make_user

_SERIAL = count()
REFUSED = ('anonymous', 'stranger', 'othermod')
SHOWN = ('author', 'moderator', 'staff')


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """A post, published until a test calls `_unpublish`, and the headers of everyone who might ask for it."""
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    community, elsewhere = make_community('unpubv3'), make_community('elsewherev3')
    people = {name: make_user(None, f'unpubv3{name}', local=True)
              for name in ('author', 'stranger', 'othermod', 'moderator', 'staff')}
    make_community_member(people['othermod'], elsewhere, is_moderator=True)
    make_community_member(people['moderator'], community, is_moderator=True)
    grant_permission(people['staff'], 'moderate all communities')
    post = make_post(community, people['author'], ap_id=f'https://test.piefed.local/post/v3u{next(_SERIAL)}')
    api_baseline.site.private_instance = False
    db.session.commit()
    return {'post': post, 'client': app.test_client(),
            'headers': {name: {'Authorization': f'Bearer {person.encode_jwt_token()}'}
                        for name, person in people.items()} | {'anonymous': {}}}


def _unpublish(world, status):
    db.session.get(Post, world['post'].id).status = status
    db.session.commit()


@pytest.mark.parametrize('status', [POST_STATUS_SCHEDULED, POST_STATUS_DRAFT, POST_STATUS_REVIEWING])
@pytest.mark.parametrize('who', REFUSED + SHOWN)
@pytest.mark.parametrize('path', ['/api/v3/post', '/api/alpha/post'])
def test_one_unpublished_post_is_read_only_by_whom_its_page_shows_it_to(world, who, status, path):
    query = {'id': world['post'].id}
    assert world['client'].get(path, query_string=query, headers=world['headers'][who]).status_code == 200
    _unpublish(world, status)
    response = world['client'].get(path, query_string=query, headers=world['headers'][who])
    assert response.status_code == (200 if who in SHOWN else (404 if path.startswith('/api/v3') else 400)), \
        response.get_data(as_text=True)


@pytest.mark.parametrize('who', ['stranger', 'othermod'])
@pytest.mark.parametrize('method, path, body', [
    ('post', '/api/v3/post/like', {'score': 1}),
    ('put', '/api/v3/post/save', {'save': True}),
    ('post', '/api/v3/comment', {'content': 'a reply'}),
])
def test_an_unpublished_post_is_not_acted_on(world, who, method, path, body):
    _unpublish(world, POST_STATUS_SCHEDULED)
    response = getattr(world['client'], method)(path, json={**body, 'post_id': world['post'].id},
                                                headers=world['headers'][who])
    assert response.status_code == 404 and response.get_json() == {'error': 'not_found'}, \
        response.get_data(as_text=True)


def test_its_author_still_acts_on_it(world):
    _unpublish(world, POST_STATUS_SCHEDULED)
    response = world['client'].put('/api/v3/post/save', json={'post_id': world['post'].id, 'save': True},
                                   headers=world['headers']['author'])
    assert response.status_code == 200 and response.get_json()['post_view']['saved'] is True
