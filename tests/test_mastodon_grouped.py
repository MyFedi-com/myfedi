"""Notifications beyond v1's list: one by id, dismissing one and clearing them all (deleting, as the web's delete),
the unread count, v2's grouped notifications (each its own group), and Mastodon's notification requests and policy,
which PieFed's notifications never fill (nothing is filtered)."""
import re
from itertools import count

import pytest

from app import db
from app.constants import NOTIF_BAN, NOTIF_FOLLOW, NOTIF_MENTION, NOTIF_REPLY, NOTIF_USER
from app.mastodon import ids
from app.models import Notification, UserMute
from app.oauth_server import tokens
from tests.factories import make_community, make_post, make_post_reply, make_user

_SERIAL = count()


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'groupme', local=True)
    other = make_user(None, 'groupother', local=True)
    community = make_community('grouped')
    access, _refresh = tokens.issue_token(registered, me, 'read write')
    reader, _refresh = tokens.issue_token(registered, me, 'read')
    me.unread_notifications = 0
    db.session.commit()
    return {'me': me, 'other': other, 'community': community, 'app': registered, 'token': access, 'reader': reader,
            'client': app.test_client()}


def _post(world):
    return make_post(world['community'], world['other'], ap_id=f'https://test.piefed.local/post/g{next(_SERIAL)}')


def _notify(world, kind, subtype='', author=None, read=False, user=None, **targets):
    notification = Notification(title='t', url='/x', user_id=(user or world['me']).id,
                                author_id=(author or world['other']).id, notif_type=kind, subtype=subtype,
                                targets=targets, read=read)
    db.session.add(notification)
    if not read and user is None:
        world['me'].unread_notifications += 1
    db.session.commit()
    return notification


def _call(world, method, path, token=None, **kwargs):
    return getattr(world['client'], method)(path, headers={'Authorization': f"Bearer {token or world['token']}"},
                                            **kwargs)


def _ok(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def test_one_notification_by_id(world):
    post = _post(world)
    mine = _notify(world, NOTIF_USER, 'new_post_from_followed_user', post_id=post.id)
    banned = _notify(world, NOTIF_BAN)
    theirs = _notify(world, NOTIF_FOLLOW, user=world['other'], author=world['me'])
    gone = _notify(world, NOTIF_USER, post_id=999999)
    entity = _ok(_call(world, 'get', f'/api/v1/notifications/{mine.id}', token=world['reader']))
    assert entity['id'] == str(mine.id) and entity['type'] == 'status'
    assert entity['status']['id'] == ids.status_id(post)
    for missing in (banned.id, theirs.id, gone.id, 2 ** 31):
        assert _call(world, 'get', f'/api/v1/notifications/{missing}').status_code == 404


def test_dismissing_deletes_and_keeps_the_unread_count(world):
    follow = _notify(world, NOTIF_FOLLOW)
    read = _notify(world, NOTIF_FOLLOW, read=True)
    assert _call(world, 'post', f'/api/v1/notifications/{follow.id}/dismiss', token=world['reader']).status_code == 403
    assert _ok(_call(world, 'post', f'/api/v1/notifications/{follow.id}/dismiss')) == {}
    assert _ok(_call(world, 'post', f'/api/v2/notifications/ungrouped-{read.id}/dismiss')) == {}
    assert Notification.query.filter_by(user_id=world['me'].id).count() == 0
    db.session.refresh(world['me'])
    assert world['me'].unread_notifications == 0
    assert _ok(_call(world, 'get', '/api/v1/notifications/unread_count')) == {'count': 0}
    assert _call(world, 'post', f'/api/v1/notifications/{follow.id}/dismiss').status_code == 404
    assert _call(world, 'post', '/api/v2/notifications/grouped-1/dismiss').status_code == 404


def test_clearing_deletes_what_an_app_is_shown_and_no_more(world):
    _notify(world, NOTIF_FOLLOW)
    _notify(world, NOTIF_MENTION, post_id=_post(world).id, subtype='post_mention')
    ban = _notify(world, NOTIF_BAN)
    others = _notify(world, NOTIF_FOLLOW, user=world['other'], author=world['me'])
    assert _ok(_call(world, 'post', '/api/v1/notifications/clear')) == {}
    assert [row.id for row in Notification.query.order_by(Notification.id)] == [ban.id, others.id]
    db.session.refresh(world['me'])
    assert world['me'].unread_notifications == 1   # the ban's, still unread on the web


def test_the_unread_count_counts_what_would_be_shown(world):
    post = _post(world)
    muted = make_user(None, 'groupmuted', local=True)
    db.session.add(UserMute(muter_id=world['me'].id, muted_id=muted.id, notifications=True))
    _notify(world, NOTIF_USER, post_id=999999)   # the post does not exist
    _notify(world, NOTIF_BAN)
    _notify(world, NOTIF_FOLLOW, author=muted)
    _notify(world, NOTIF_FOLLOW, read=True)
    _notify(world, NOTIF_REPLY, comment_id=make_post_reply(post, world['other']).id)
    _notify(world, NOTIF_FOLLOW)
    for path in ('/api/v1/notifications/unread_count', '/api/v2/notifications/unread_count'):
        assert _ok(_call(world, 'get', path, token=world['reader'])) == {'count': 2}
        assert _ok(_call(world, 'get', path, query_string={'limit': 1})) == {'count': 1}
        assert _ok(_call(world, 'get', path, query_string={'types[]': 'follow'})) == {'count': 1}
        assert _ok(_call(world, 'get', path, query_string={'limit': 'many'})) == {'count': 2}


def test_v2_groups_are_one_notification_each(world):
    post = _post(world)
    comment = make_post_reply(post, world['other'])
    third = make_user(None, 'groupthird', local=True)
    follow = _notify(world, NOTIF_FOLLOW)
    first = _notify(world, NOTIF_REPLY, comment_id=comment.id)
    second = _notify(world, NOTIF_MENTION, author=third, comment_id=comment.id)
    response = _call(world, 'get', '/api/v2/notifications', token=world['reader'])
    results = _ok(response)
    assert [group['group_key'] for group in results['notification_groups']] == \
        [f'ungrouped-{second.id}', f'ungrouped-{first.id}', f'ungrouped-{follow.id}']
    newest = results['notification_groups'][0]
    assert newest == {'group_key': f'ungrouped-{second.id}', 'notifications_count': 1, 'type': 'mention',
                      'most_recent_notification_id': second.id, 'page_min_id': str(second.id),
                      'page_max_id': str(second.id), 'latest_page_notification_at': newest['latest_page_notification_at'],
                      'sample_account_ids': [str(third.id)], 'status_id': ids.status_id(comment)}
    assert results['notification_groups'][2]['status_id'] is None
    assert sorted(account['id'] for account in results['accounts']) == sorted([str(world['other'].id), str(third.id)])
    assert [status['id'] for status in results['statuses']] == [ids.status_id(comment)]
    assert re.search(rf'max_id={follow.id}>; rel="next"', response.headers['Link'])
    empty = _call(world, 'get', '/api/v2/notifications', query_string={'max_id': follow.id})
    assert _ok(empty) == {'accounts': [], 'statuses': [], 'notification_groups': []}


def test_one_group_and_its_accounts(world):
    follow = _notify(world, NOTIF_FOLLOW)
    group = _ok(_call(world, 'get', f'/api/v2/notifications/ungrouped-{follow.id}'))
    assert [entry['group_key'] for entry in group['notification_groups']] == [f'ungrouped-{follow.id}']
    accounts = _ok(_call(world, 'get', f'/api/v2/notifications/ungrouped-{follow.id}/accounts'))
    assert [account['id'] for account in accounts] == [str(world['other'].id)]
    for key in ('ungrouped-99999999', 'favourite-1', f'ungrouped-{follow.id}0000000000'):
        assert _call(world, 'get', f'/api/v2/notifications/{key}').status_code == 404
        assert _call(world, 'get', f'/api/v2/notifications/{key}/accounts').status_code == 404


def test_nothing_is_ever_a_notification_request(world):
    assert _ok(_call(world, 'get', '/api/v1/notifications/requests', token=world['reader'])) == []
    assert _ok(_call(world, 'get', '/api/v1/notifications/requests/merged')) == {'merged': True}
    assert _call(world, 'get', '/api/v1/notifications/requests/5').status_code == 404
    for action in ('accept', 'dismiss'):
        assert _call(world, 'post', f'/api/v1/notifications/requests/5/{action}').status_code == 404
        assert _ok(_call(world, 'post', f'/api/v1/notifications/requests/{action}', json={'id': ['5']})) == {}
        assert _call(world, 'post', f'/api/v1/notifications/requests/{action}',
                     token=world['reader']).status_code == 403


def test_the_policy_can_be_set_only_to_accept_everything(world):
    policy = _ok(_call(world, 'patch', '/api/v2/notifications/policy', json={'for_not_following': 'accept'}))
    assert policy['for_not_following'] == 'accept' and policy['summary']['pending_requests_count'] == 0
    assert _ok(_call(world, 'patch', '/api/v2/notifications/policy', data={'for_new_accounts': 'accept'}))
    assert _ok(_call(world, 'patch', '/api/v2/notifications/policy', json=['not', 'an', 'object']))
    refused = _call(world, 'patch', '/api/v2/notifications/policy', json={'for_private_mentions': 'filter'})
    assert refused.status_code == 422 and 'accepted' in refused.get_json()['error']
    assert _call(world, 'patch', '/api/v2/notifications/policy', token=world['reader']).status_code == 403
