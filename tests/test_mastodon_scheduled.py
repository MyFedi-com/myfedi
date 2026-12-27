"""Scheduled statuses from a Mastodon app: `scheduled_at` makes a scheduled post, and the person's scheduled posts are
listed, rescheduled and cancelled.
"""
import re
from datetime import timedelta

import pytest
from cachelib import SimpleCache

from app import cache, db
from app.constants import COMMUNITY_KIND_MICROBLOGS, POST_STATUS_PUBLISHED, POST_STATUS_SCHEDULED
from app.mastodon import scheduled
from app.models import Post, utcnow
from app.oauth_server import tokens
from tests.factories import make_community, make_post, make_user


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'schedme', local=True, with_keys=True)
    other = make_user(None, 'schedother', local=True, with_keys=True)
    make_community('microblogs').kind = COMMUNITY_KIND_MICROBLOGS
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write')
    theirs, _refresh = tokens.issue_token(registered, other, 'read write')
    return {'me': me, 'other': other, 'app': registered, 'token': access, 'theirs': theirs,
            'client': app.test_client()}


def _call(world, method, path, token=None, **kwargs):
    return getattr(world['client'], method)(path, headers={'Authorization': f"Bearer {token or world['token']}"},
                                            **kwargs)


def _ok(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _iso(moment) -> str:
    return moment.strftime('%Y-%m-%dT%H:%M:%S.000Z')


def _schedule(world, text, when, **extra):
    return _call(world, 'post', '/api/v1/statuses', json={'status': text, 'scheduled_at': _iso(when), **extra})


def test_scheduled_at_makes_a_scheduled_post_not_a_published_one(world):
    when = (utcnow() + timedelta(days=2)).replace(microsecond=0)
    entity = _ok(_schedule(world, 'Later, please', when, spoiler_text='cw', sensitive=True))
    post = db.session.get(Post, int(entity['id']))
    assert post.status == POST_STATUS_SCHEDULED and post.status != POST_STATUS_PUBLISHED
    assert entity['scheduled_at'] == _iso(when) and entity['params']['text'] == 'Later, please'
    assert entity['params']['spoiler_text'] == 'cw' and entity['params']['sensitive'] is True
    assert entity['params']['visibility'] == 'public' and entity['media_attachments'] == []


@pytest.mark.parametrize('value, reason', [('soon', 'not a time'), ('2030-01-01T00:00:00', 'time zone'),
                                           ('PAST', '5 minutes')])
def test_a_time_that_is_none_or_too_soon_is_refused(world, value, reason):
    if value == 'PAST':
        value = _iso(utcnow() + timedelta(minutes=2))
    response = _call(world, 'post', '/api/v1/statuses', json={'status': 'x', 'scheduled_at': value})
    assert response.status_code == 422 and reason in response.get_json()['error']
    assert Post.query.filter_by(user_id=world['me'].id).count() == 0


def test_a_comment_or_a_direct_message_is_not_scheduled(world):
    post = make_post(make_community('schedreplies'), world['other'], ap_id='https://test.piefed.local/post/sr1')
    from_now = utcnow() + timedelta(days=1)
    for extra in ({'in_reply_to_id': str(post.id)}, {'visibility': 'direct'}):
        response = _schedule(world, '@schedother hi', from_now, **extra)
        assert response.status_code == 422 and 'schedules posts' in response.get_json()['error']


def test_the_scheduled_posts_are_listed_read_rescheduled_and_cancelled(world):
    assert _ok(_call(world, 'get', '/api/v1/scheduled_statuses')) == []
    first = _ok(_schedule(world, 'first', utcnow() + timedelta(days=1)))
    second = _ok(_schedule(world, 'second', utcnow() + timedelta(days=3)))
    _ok(_call(world, 'post', '/api/v1/statuses', token=world['theirs'],
              json={'status': 'theirs', 'scheduled_at': _iso(utcnow() + timedelta(days=1))}))
    response = _call(world, 'get', '/api/v1/scheduled_statuses', query_string={'limit': 1})
    assert [entry['id'] for entry in _ok(response)] == [second['id']]
    older = re.search(r'max_id=(\d+)>; rel="next"', response.headers['Link']).group(1)
    assert [entry['id'] for entry in _ok(_call(world, 'get', '/api/v1/scheduled_statuses',
                                               query_string={'max_id': older}))] == [first['id']]
    assert _ok(_call(world, 'get', f"/api/v1/scheduled_statuses/{first['id']}"))['params']['text'] == 'first'

    later = (utcnow() + timedelta(days=5)).replace(microsecond=0)
    moved = _ok(_call(world, 'put', f"/api/v1/scheduled_statuses/{first['id']}", json={'scheduled_at': _iso(later)}))
    assert moved['scheduled_at'] == _iso(later) and moved['params']['text'] == 'first'
    assert db.session.get(Post, int(first['id'])).status == POST_STATUS_SCHEDULED
    for body in ({}, {'scheduled_at': 'no'}):
        assert _call(world, 'put', f"/api/v1/scheduled_statuses/{first['id']}", json=body).status_code == 422
    assert _call(world, 'put', f"/api/v1/scheduled_statuses/{first['id']}", json=['x']).status_code == 422

    assert _ok(_call(world, 'delete', f"/api/v1/scheduled_statuses/{second['id']}")) == {}
    assert db.session.get(Post, int(second['id'])).deleted is True
    assert [entry['id'] for entry in _ok(_call(world, 'get', '/api/v1/scheduled_statuses'))] == [first['id']]


def test_a_rescheduling_in_the_authors_timezone_keeps_the_instant(world):
    world['me'].timezone = 'America/New_York'
    db.session.commit()
    made = _ok(_schedule(world, 'zoned', utcnow() + timedelta(days=1)))
    later = (utcnow() + timedelta(days=4)).replace(microsecond=0)
    moved = _ok(_call(world, 'put', f"/api/v1/scheduled_statuses/{made['id']}", data={'scheduled_at': _iso(later)}))
    assert moved['scheduled_at'] == _iso(later)
    assert db.session.get(Post, int(made['id'])).timezone == 'America/New_York'


def test_someone_elses_or_a_published_post_is_no_scheduled_status(world):
    theirs = _ok(_call(world, 'post', '/api/v1/statuses', token=world['theirs'],
                       json={'status': 'theirs', 'scheduled_at': _iso(utcnow() + timedelta(days=1))}))
    published = _ok(_call(world, 'post', '/api/v1/statuses', json={'status': 'now'}))
    for raw in (theirs['id'], str(db.session.query(Post.id).filter(Post.user_id == world['me'].id).scalar()),
                str(2 ** 31)):
        assert _call(world, 'get', f'/api/v1/scheduled_statuses/{raw}').status_code == 404
        assert _call(world, 'put', f'/api/v1/scheduled_statuses/{raw}',
                     json={'scheduled_at': _iso(utcnow() + timedelta(days=1))}).status_code == 404
        assert _call(world, 'delete', f'/api/v1/scheduled_statuses/{raw}').status_code == 404
    assert published['id']


def test_a_failed_reschedule_or_cancel_is_mastodons_refusal(world, monkeypatch):
    made = _ok(_schedule(world, 'refused', utcnow() + timedelta(days=1)))

    def refuse(*args, **kwargs):
        raise Exception('not now')
    monkeypatch.setattr(scheduled, 'put_post', refuse)
    monkeypatch.setattr(scheduled.shared_post, 'delete_post', refuse)
    response = _call(world, 'put', f"/api/v1/scheduled_statuses/{made['id']}",
                     json={'scheduled_at': _iso(utcnow() + timedelta(days=2))})
    assert response.status_code == 422 and response.get_json()['error'] == 'not now'
    assert _call(world, 'delete', f"/api/v1/scheduled_statuses/{made['id']}").status_code == 422


def test_an_idempotent_repeat_answers_the_scheduled_status_again(world, app, monkeypatch):
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    when = utcnow() + timedelta(days=1)
    headers = {'Authorization': f"Bearer {world['token']}", 'Idempotency-Key': 'once'}
    first = world['client'].post('/api/v1/statuses', headers=headers, json={'status': 'once', 'scheduled_at': _iso(when)})
    again = world['client'].post('/api/v1/statuses', headers=headers, json={'status': 'once', 'scheduled_at': _iso(when)})
    assert first.get_json()['id'] == again.get_json()['id'] and 'scheduled_at' in again.get_json()
