"""C2S stage 8, the owner marks their notifications read (spec
docs/superpowers/specs/2026-12-20-c2s-notifications-read-state-design.md §5): each notification item names its row,
and an outbox Read of a row marks the owner's notifications up to it read, kept on this server."""
import json
from itertools import count

import pytest

from app import db
from app.constants import NOTIF_BAN, NOTIF_FOLLOW, NOTIF_MENTION, NOTIF_REPLY
from app.models import ActivityPubLog, Notification
from app.oauth_server import tokens
from tests.factories import make_community, make_post, make_post_reply, make_user

_SERIAL = count()
AS = 'application/activity+json'

UNNAMED = 998   # a notification type no list names (app.mastodon.kinds.KINDS), so the collection leaves it out


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'readstateme', local=True, with_keys=True)
    other = make_user(None, 'readstateother', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    community = make_community('readstatecommunity')
    db.session.commit()
    write, _refresh = tokens.issue_token(registered, me, 'read:notifications write:statuses')
    narrow, _refresh = tokens.issue_token(registered, me, 'read:notifications write:favourites')
    others, _refresh = tokens.issue_token(registered, other, 'write:statuses')
    return {'me': me, 'other': other, 'community': community, 'token': write, 'narrow': narrow, 'others': others,
            'client': app.test_client()}


def _notify(world, kind, read=False, user=None):
    post = make_post(world['community'], world['me'], ap_id=f'https://test.piefed.local/post/rs{next(_SERIAL)}')
    comment = make_post_reply(post, world['other'])
    comment.ap_id = f'https://test.piefed.local/comment/rs{next(_SERIAL)}'
    db.session.commit()
    targets = {} if kind == NOTIF_FOLLOW else {'post_id': post.id, 'comment_id': comment.id}
    notification = Notification(title='t', url='/x', user_id=(user or world['me']).id, author_id=world['other'].id,
                                notif_type=kind, subtype='', targets=targets, read=read)
    db.session.add(notification)
    db.session.commit()
    return notification


def _address(world, notification_id, user=None) -> str:
    return f"{(user or world['me']).public_url()}/notifications#{notification_id}"


def _read(world, obj, token=None, user=None, **extra):
    body = {'type': 'Read', 'object': obj, **extra}
    return world['client'].post(f"/u/{(user or world['me']).user_name}/outbox", data=json.dumps(body),
                                headers={'Authorization': f"Bearer {token or world['token']}"}, content_type=AS)


def _items(world) -> list[dict]:
    response = world['client'].get(f"/u/{world['me'].user_name}/notifications?page=true",
                                   headers={'Accept': AS, 'Authorization': f"Bearer {world['token']}"})
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _read_flags(*rows) -> list[bool]:
    return [db.session.get(Notification, row.id).read for row in rows]


# ------------------------------------------------------------------------------------------------------------- R1


def test_each_item_names_its_notification_row_and_the_term_is_defined(world):
    follow, reply = _notify(world, NOTIF_FOLLOW), _notify(world, NOTIF_REPLY)
    page = _items(world)
    named = {item['notification']: item for item in page['orderedItems']}
    assert set(named) == {_address(world, follow.id), _address(world, reply.id)}
    assert named[_address(world, follow.id)]['id'] == _address(world, follow.id)   # a Follow's id is its row's
    assert named[_address(world, reply.id)]['type'] == 'Create'
    terms = page['@context'][-1]
    assert terms['notification'] == {'@id': 'c2s:notification', '@type': '@id'}


# ------------------------------------------------------------------------------------------------------------- R2


def test_a_read_marks_the_listed_kinds_up_to_its_row_and_sets_the_unread_count(world):
    older, ban, unnamed, marker, later = (_notify(world, NOTIF_MENTION), _notify(world, NOTIF_BAN),
                                          _notify(world, UNNAMED), _notify(world, NOTIF_FOLLOW),
                                          _notify(world, NOTIF_REPLY))
    theirs_id = _notify(world, NOTIF_REPLY, user=world['other']).id
    response = _read(world, {'id': _address(world, marker.id), 'type': 'Link'})
    assert response.status_code == 201, response.get_data(as_text=True)
    assert _read_flags(older, ban, marker) == [True, True, True]   # a ban is listed since stage 24 (W1)
    assert _read_flags(unnamed, later) == [False, False]   # a kind no list names, and one after the position
    assert db.session.get(Notification, theirs_id).read is False
    assert db.session.get(type(world['me']), world['me'].id).unread_notifications == 2
    assert [item.get('unread') for item in _items(world)['orderedItems']] == [True, None, None, None]


def test_a_repeated_read_is_answered_the_same_way(world):
    marker = _notify(world, NOTIF_REPLY)
    first, second = _read(world, _address(world, marker.id)), _read(world, _address(world, marker.id))
    assert (first.status_code, second.status_code) == (201, 201)
    assert first.headers['Location'] != second.headers['Location']


# ------------------------------------------------------------------------------------------------------------- R3


@pytest.mark.parametrize('obj', [
    lambda w, n, b: _address(w, n.id, w['other']),            # another account's notifications
    lambda w, n, b: _address(w, n.id + 1000),                 # no such row
    lambda w, n, b: _address(w, b.id),                        # a kind the collection does not list (no name)
    lambda w, n, b: _address(w, ''),                         # no position
    lambda w, n, b: _address(w, f'{n.id}x'),
    lambda w, n, b: _address(w, '0'),
    lambda w, n, b: _address(w, '99999999999'),               # beyond the column's range
    lambda w, n, b: _address(w, '١'),                         # a digit, but not an ASCII one
    lambda w, n, b: f"{w['me'].public_url()}/outbox#{n.id}",
    lambda w, n, b: None,
    lambda w, n, b: [_address(w, n.id)],
])
def test_a_read_of_anything_but_the_owners_own_row_is_an_unknown_object(world, obj):
    notification, unnamed = _notify(world, NOTIF_REPLY), _notify(world, UNNAMED)
    response = _read(world, obj(world, notification, unnamed))
    assert (response.status_code, response.get_json()) == (422, {'error': 'unknown object'})
    assert _read_flags(notification, unnamed) == [False, False]


def test_a_row_of_another_account_is_unknown_even_by_its_own_address(world):
    theirs = _notify(world, NOTIF_REPLY, user=world['other'])
    response = _read(world, _address(world, theirs.id, world['other']))
    assert response.status_code == 422
    assert _read_flags(theirs) == [False]


def test_an_undo_of_a_read_is_unsupported(world):
    marker = _notify(world, NOTIF_REPLY)
    body = {'type': 'Undo', 'object': {'type': 'Read', 'actor': world['me'].public_url(),
                                       'object': _address(world, marker.id)}}
    response = world['client'].post(f"/u/{world['me'].user_name}/outbox", data=json.dumps(body),
                                    headers={'Authorization': f"Bearer {world['token']}"}, content_type=AS)
    assert (response.status_code, response.get_json()) == (422, {'error': 'unsupported activity'})


def test_who_may_send_a_read(world):
    marker = _notify(world, NOTIF_REPLY)
    narrow = _read(world, _address(world, marker.id), token=world['narrow'])
    assert narrow.status_code == 403
    assert 'scope="write:statuses"' in narrow.headers['WWW-Authenticate']
    assert _read(world, _address(world, marker.id), token=world['others']).status_code == 403
    anonymous = world['client'].post(f"/u/{world['me'].user_name}/outbox", content_type=AS,
                                     data=json.dumps({'type': 'Read', 'object': _address(world, marker.id)}))
    assert anonymous.status_code == 401
    assert _read_flags(marker) == [False]


# ------------------------------------------------------------------------------------------------------------- R4


def test_the_answer_has_no_addressing_and_is_served_to_no_one(world):
    marker = _notify(world, NOTIF_REPLY)
    logged_before = ActivityPubLog.query.filter_by(direction='out').count()
    response = _read(world, _address(world, marker.id), to=['https://www.w3.org/ns/activitystreams#Public'],
                     cc=[world['other'].public_url()], bcc=[world['other'].public_url()], audience=['x'])
    activity = response.get_json()
    assert response.status_code == 201
    assert response.headers['Location'] == activity['id']
    assert {key: value for key, value in activity.items() if key not in ('@context', 'id')} == \
        {'type': 'Read', 'actor': world['me'].public_url(), 'object': _address(world, marker.id)}
    assert '/activities/read/' in activity['id']
    assert ActivityPubLog.query.filter_by(direction='out').count() == logged_before + 1   # the Read alone
    served = world['client'].get(activity['id'].replace('https://test.piefed.local', ''), headers={'Accept': AS})
    assert served.status_code == 404
