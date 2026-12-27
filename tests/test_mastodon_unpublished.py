"""A post not yet published (scheduled, a draft or held for review) through the Mastodon API. As on its web page, its
author, its community's moderators and staff who moderate every community may read it, and nobody else: not by id, in a
thread or several at once, nor through an action or a list that takes a status id.
"""
from itertools import count

import pytest

from app import db
from app.constants import POST_STATUS_DRAFT, POST_STATUS_REVIEWING, POST_STATUS_SCHEDULED
from app.mastodon import ids
from app.models import Post
from app.oauth_server import tokens
from tests.factories import grant_permission, make_community, make_community_member, make_post, make_post_reply, \
    make_user

_SERIAL = count()


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read write follow', None)
    community, elsewhere = make_community('unpublished'), make_community('elsewhere')
    people = {name: make_user(None, f'unpub{name}', local=True)
              for name in ('author', 'stranger', 'othermod', 'moderator', 'staff')}
    make_community_member(people['othermod'], elsewhere, is_moderator=True)
    make_community_member(people['moderator'], community, is_moderator=True)
    grant_permission(people['staff'], 'moderate all communities')
    post = make_post(community, people['author'], ap_id=f'https://test.piefed.local/post/u{next(_SERIAL)}')
    reply = make_post_reply(post, people['author'])
    api_baseline.site.private_instance = False
    db.session.commit()
    tokens_of = {name: tokens.issue_token(registered, person, 'read write follow')[0]
                 for name, person in people.items()}
    return {'post': post, 'reply': reply, 'tokens': tokens_of, 'client': app.test_client()}


def _as(world, who, method, path, **kwargs):
    headers = {'Authorization': f"Bearer {world['tokens'][who]}"} if who != 'anonymous' else {}
    return getattr(world['client'], method)(path, headers=headers, **kwargs)


def _unpublish(world, status=POST_STATUS_SCHEDULED):
    db.session.get(Post, world['post'].id).status = status
    db.session.commit()


REFUSED = ('anonymous', 'stranger', 'othermod')
SHOWN = ('author', 'moderator', 'staff')


@pytest.mark.parametrize('status', [POST_STATUS_SCHEDULED, POST_STATUS_DRAFT, POST_STATUS_REVIEWING])
@pytest.mark.parametrize('who', REFUSED + SHOWN)
def test_one_status_and_its_thread(world, who, status):
    post, reply = ids.status_id(world['post']), ids.status_id(world['reply'])
    for path in (f'/api/v1/statuses/{post}', f'/api/v1/statuses/{post}/context', f'/api/v1/statuses/{reply}',
                 f'/api/v1/statuses/{reply}/context'):
        assert _as(world, who, 'get', path).status_code == 200, path   # published: anyone may read it
    _unpublish(world, status)
    for path in (f'/api/v1/statuses/{post}', f'/api/v1/statuses/{post}/context', f'/api/v1/statuses/{reply}',
                 f'/api/v1/statuses/{reply}/context', f'/api/v1/statuses/{post}/history',
                 f'/api/v1/statuses/{post}/reblogged_by', f'/api/v1/statuses/{post}/quotes'):
        assert _as(world, who, 'get', path).status_code == (404 if who in REFUSED else 200), path


@pytest.mark.parametrize('who', REFUSED + SHOWN)
def test_several_statuses_at_once(world, who):
    _unpublish(world)
    wanted = [ids.status_id(world['post']), ids.status_id(world['reply'])]
    listed = _as(world, who, 'get', '/api/v1/statuses', query_string={'id[]': wanted}).get_json()
    assert [status['id'] for status in listed] == ([] if who in REFUSED else wanted)


@pytest.mark.parametrize('who', ['stranger', 'othermod'])
def test_an_unpublished_post_is_not_acted_on_or_replied_to(world, who):
    _unpublish(world)
    post = ids.status_id(world['post'])
    for action in ('favourite', 'bookmark', 'reblog'):
        assert _as(world, who, 'post', f'/api/v1/statuses/{post}/{action}').status_code == 404
    reply = _as(world, who, 'post', '/api/v1/statuses', json={'status': 'early', 'in_reply_to_id': post})
    assert reply.status_code == 404
