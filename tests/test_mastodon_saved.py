"""What a person keeps, from a Mastodon app: bookmarks, favourites (upvotes), blocks and domain blocks (instance
blocks), paged by when each was kept, and the Relationship's domain_blocking and note."""
import re
from datetime import datetime, timedelta
from itertools import count

import pytest

from app import db
from app.constants import VISIBILITY_FOLLOWERS
from app.mastodon import ids, keyed
from app.models import Instance, InstanceBlock, PostBookmark, PostReplyBookmark, PostReplyVote, PostVote, UserBlock, UserNote
from app.oauth_server import tokens
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_user

_SERIAL = count()
T0 = datetime(2026, 1, 1, 12, 0, 0)


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'keeper', local=True)
    author = make_user(None, 'kept', local=True)
    community = make_community('keeping')
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    return {'me': me, 'author': author, 'community': community, 'app': registered, 'token': access,
            'client': app.test_client()}


def _post(world):
    return make_post(world['community'], world['author'], ap_id=f'https://test.piefed.local/post/k{next(_SERIAL)}')


def _call(world, method, path, token=None, **kwargs):
    headers = {'Authorization': f"Bearer {token or world['token']}"}
    return getattr(world['client'], method)(path, headers=headers, **kwargs)


def _ok(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _next(response) -> str:
    return re.search(r'max_id=(\d+)>; rel="next"', response.headers['Link']).group(1)


def _prev(response) -> str:
    return re.search(r'min_id=(\d+)>; rel="prev"', response.headers['Link']).group(1)


def test_a_cursor_names_its_marker_and_a_bad_one_bounds_nothing():
    when = datetime(2026, 3, 4, 5, 6, 7, 891011)
    assert keyed.parse(keyed.cursor(when, 1, 42)) == (when, 1, 42)
    assert keyed.parse(keyed.cursor(None, 0, 7)) == (keyed.EPOCH, 0, 7)
    assert keyed.parse(keyed.cursor(datetime(1990, 1, 1), 0, 7)) == (keyed.EPOCH, 0, 7)   # before 2000: its start
    for junk in ('', 'abc', '1' * 11, '1' * 29, '5' + '2' + '0' * 10):
        assert keyed.parse(junk) is None


def test_bookmarks_are_listed_newest_kept_first_with_posts_and_comments_merged(world):
    first, second = _post(world), _post(world)
    comment = make_post_reply(first, world['author'])
    db.session.add_all([PostBookmark(user_id=world['me'].id, post_id=first.id, created_at=T0),
                        PostReplyBookmark(user_id=world['me'].id, post_reply_id=comment.id, created_at=T0),
                        PostBookmark(user_id=world['me'].id, post_id=second.id, created_at=T0 + timedelta(hours=1)),
                        PostBookmark(user_id=world['author'].id, post_id=first.id, created_at=T0)])
    db.session.commit()
    expected = [ids.status_id(second), ids.status_id(comment), ids.status_id(first)]
    listed = _ok(_call(world, 'get', '/api/v1/bookmarks'))
    assert [status['id'] for status in listed] == expected
    assert all(status['bookmarked'] for status in listed)

    page = _call(world, 'get', '/api/v1/bookmarks', query_string={'limit': 1})
    assert [status['id'] for status in page.get_json()] == expected[:1]
    page = _call(world, 'get', '/api/v1/bookmarks', query_string={'limit': 1, 'max_id': _next(page)})
    assert [status['id'] for status in page.get_json()] == expected[1:2]
    older = _call(world, 'get', '/api/v1/bookmarks', query_string={'max_id': _next(page)})
    assert [status['id'] for status in older.get_json()] == expected[2:]
    newer = _call(world, 'get', '/api/v1/bookmarks', query_string={'min_id': _next(older), 'limit': 1})
    assert [status['id'] for status in newer.get_json()] == expected[1:2]   # the oldest of those newer
    since = _call(world, 'get', '/api/v1/bookmarks', query_string={'since_id': _prev(newer)})
    assert [status['id'] for status in since.get_json()] == expected[:1]
    beyond = _call(world, 'get', '/api/v1/bookmarks', query_string={'min_id': _prev(since)})
    assert beyond.get_json() == [] and 'rel="next"' not in beyond.headers.get('Link', '')


def test_a_bookmark_of_what_the_viewer_may_no_longer_read_is_left_out(world):
    gone, hidden = _post(world), _post(world)
    gone.deleted = True
    hidden.visibility = VISIBILITY_FOLLOWERS
    db.session.add_all([PostBookmark(user_id=world['me'].id, post_id=gone.id),
                        PostBookmark(user_id=world['me'].id, post_id=hidden.id)])
    db.session.commit()
    response = _call(world, 'get', '/api/v1/bookmarks')
    assert _ok(response) == [] and 'rel="next"' in response.headers['Link']


def test_favourites_are_upvotes(world):
    liked, disliked = _post(world), _post(world)
    comment = make_post_reply(liked, world['author'])
    db.session.add_all([PostVote(user_id=world['me'].id, author_id=world['author'].id, post_id=liked.id, effect=1,
                                 created_at=T0),
                        PostVote(user_id=world['me'].id, author_id=world['author'].id, post_id=disliked.id, effect=-1,
                                 created_at=T0),
                        PostReplyVote(user_id=world['me'].id, author_id=world['author'].id,
                                      post_reply_id=comment.id, effect=1, created_at=T0 + timedelta(minutes=1))])
    db.session.commit()
    listed = _ok(_call(world, 'get', '/api/v1/favourites'))
    assert [status['id'] for status in listed] == [ids.status_id(comment), ids.status_id(liked)]


def test_blocks_list_the_accounts_blocked(world):
    blocked, deleted = make_user(None, 'blockedone', local=True), make_user(None, 'blockedgone', local=True)
    deleted.deleted = True
    db.session.add_all([UserBlock(blocker_id=world['me'].id, blocked_id=blocked.id, created_at=T0),
                        UserBlock(blocker_id=world['me'].id, blocked_id=deleted.id, created_at=T0),
                        UserBlock(blocker_id=world['author'].id, blocked_id=world['me'].id, created_at=T0)])
    db.session.commit()
    response = _call(world, 'get', '/api/v1/blocks')
    assert [account['id'] for account in _ok(response)] == [str(blocked.id)]
    assert 'rel="next"' in response.headers['Link']
    empty = _call(world, 'get', '/api/v1/blocks', token=tokens.issue_token(world['app'], world['author'], 'read')[0],
                  query_string={'max_id': '1' * 12})
    assert _ok(empty) == []


@pytest.mark.parametrize('path', ['/api/v1/bookmarks', '/api/v1/favourites', '/api/v1/blocks',
                                  '/api/v1/domain_blocks'])
def test_each_list_needs_its_read_scope(world, path):
    writer, _refresh = tokens.issue_token(world['app'], world['me'], 'write')
    assert _call(world, 'get', path, token=writer).status_code == 403
    assert world['client'].get(path).status_code == 401


def test_a_domain_block_is_an_instance_block(world):
    assert _ok(_call(world, 'get', '/api/v1/domain_blocks')) == []
    far = make_instance('far.example')
    other = make_instance('other.example')
    person = make_user(far, 'faraway')
    blocked = _call(world, 'post', '/api/v1/domain_blocks', json={'domain': 'FAR.example.'})
    assert _ok(blocked) == {}
    assert InstanceBlock.query.filter_by(user_id=world['me'].id, instance_id=far.id).count() == 1
    _ok(_call(world, 'post', '/api/v1/domain_blocks', data={'domain': 'other.example'}))   # a form, as Tusky sends it
    assert _ok(_call(world, 'get', '/api/v1/domain_blocks')) == ['other.example', 'far.example']
    relation = _ok(_call(world, 'get', '/api/v1/accounts/relationships', query_string={'id[]': person.id}))
    assert relation[0]['domain_blocking'] is True
    assert _ok(_call(world, 'delete', '/api/v1/domain_blocks', query_string={'domain': 'far.example'})) == {}
    assert InstanceBlock.query.filter_by(user_id=world['me'].id, instance_id=far.id).count() == 0
    relation = _ok(_call(world, 'get', '/api/v1/accounts/relationships', query_string={'id[]': person.id}))
    assert relation[0]['domain_blocking'] is False
    assert _ok(_call(world, 'delete', '/api/v1/domain_blocks', json={'domain': 'never.example'})) == {}
    assert _ok(_call(world, 'get', '/api/v1/domain_blocks')) == ['other.example']
    assert other.id


def test_a_domain_block_is_refused_what_cannot_be_blocked(world):
    assert _call(world, 'post', '/api/v1/domain_blocks', json={}).status_code == 422
    assert _call(world, 'post', '/api/v1/domain_blocks', json={'domain': 7}).status_code == 422
    assert _call(world, 'delete', '/api/v1/domain_blocks', json={'domain': ' '}).status_code == 422
    assert _call(world, 'post', '/api/v1/domain_blocks', json={'domain': 'unknown.example'}).status_code == 422
    own = _call(world, 'post', '/api/v1/domain_blocks',
                json={'domain': db.session.get(Instance, world['me'].instance_id).domain})
    assert own.status_code == 422 and 'local instance' in own.get_json()['error']
    assert InstanceBlock.query.filter_by(user_id=world['me'].id).count() == 0


def test_the_relationship_carries_the_viewers_note(world):
    db.session.add(UserNote(user_id=world['me'].id, target_id=world['author'].id, body='met at the meetup'))
    db.session.commit()
    relation = _ok(_call(world, 'get', '/api/v1/accounts/relationships', query_string={'id[]': world['author'].id}))
    assert relation[0]['note'] == 'met at the meetup'
