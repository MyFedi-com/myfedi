"""Every kind of notification the website lists, in the owner's C2S notifications collection and in Web Push for a
subscription that asks for them with `piefed`. A Mastodon app's subscription sees no change.
"""
import json
from unittest.mock import patch

import pytest

import app.mastodon.notifications as gate
import app.push_delivery as delivery
from app import db
from app.activitypub.c2s_reading import message_item, unread_notifications_count
from app.activitypub.person import conversation_url
from app.activitypub.util import create_activity_of
from app.constants import NOTIF_ANSWER, NOTIF_BAN, NOTIF_COMMUNITY, NOTIF_DEFAULT, NOTIF_FEED, NOTIF_FOLLOW, \
    NOTIF_FOLLOW_REQUEST, NOTIF_MENTION, NOTIF_MESSAGE, NOTIF_MODERATION, NOTIF_NEW_MOD, NOTIF_NEW_POST, NOTIF_POST, \
    NOTIF_REGISTRATION, NOTIF_REMINDER, NOTIF_REPLY, NOTIF_REPORT, NOTIF_REPORT_ESCALATION, NOTIF_TOPIC, NOTIF_UNBAN, \
    NOTIF_USER, SRC_API
from app.mastodon.kinds import KINDS
from app.models import ChatMessage, Notification, PushSubscription
from app.oauth_server import tokens
from app.shared.user import mute_user
from app.utils import Authorised
from tests.factories import make_chat_message, make_community, make_conversation, make_post, make_user
from tests.test_c2s_notifications import _all, _comment, _post
from tests.test_mastodon_push import ENDPOINT
from tests.test_webpush import AUTH, UA_PUBLIC

WITHOUT_ACTIVITY = {NOTIF_MESSAGE: 'message', NOTIF_BAN: 'ban', NOTIF_UNBAN: 'unban', NOTIF_NEW_MOD: 'new_moderator',
                    NOTIF_MODERATION: 'moderation', NOTIF_ANSWER: 'answer', NOTIF_REMINDER: 'reminder',
                    NOTIF_REPORT: 'report', NOTIF_REPORT_ESCALATION: 'report_escalation',
                    NOTIF_REGISTRATION: 'registration', NOTIF_NEW_POST: 'post_to_approve', NOTIF_DEFAULT: 'other'}


@pytest.fixture
def world(app, api_baseline):
    """The world of tests.test_c2s_notifications, whose helpers these tests share: the owner, another person, a
    community and a token to read notifications.
    """
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'notifyme', local=True, with_keys=True)
    other = make_user(None, 'notifyother', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    community = make_community('notifycommunity')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read:notifications')
    return {'me': me, 'other': other, 'community': community, 'app': registered, 'token': access,
            'client': app.test_client()}


@pytest.fixture(autouse=True)
def no_task_inside_the_commit(monkeypatch):
    """Committing a notification would otherwise queue a push."""
    monkeypatch.setattr(delivery.push_task, 'delay', lambda ids: None)


def _row(world, kind, *, title='Something happened', url='/n/1', author='other', read=False, **targets):
    """A notification to the owner."""
    row = Notification(title=title, url=url, user_id=world['me'].id,
                       author_id=world[author].id if author else None, notif_type=kind, targets=targets, read=read)
    db.session.add(row)
    db.session.commit()
    return row


def _address(world, row) -> str:
    """The address the collection gives a notification."""
    return f"{world['me'].public_url()}/notifications#{row.id}"


def test_the_names_are_the_specs_for_every_kind():
    assert KINDS == {NOTIF_POST: 'comment', NOTIF_REPLY: 'reply', NOTIF_MENTION: 'mention', NOTIF_FOLLOW: 'follow',
                     NOTIF_FOLLOW_REQUEST: 'follow_request', NOTIF_USER: 'post_by_person',
                     NOTIF_COMMUNITY: 'post_in_community', NOTIF_TOPIC: 'post_in_topic', NOTIF_FEED: 'post_in_topic',
                     **WITHOUT_ACTIVITY}


def test_every_kind_is_listed_newest_first_naming_its_kind(world):
    post = _post(world)
    comment = _comment(world, post)
    rows = [_row(world, NOTIF_REPLY, post_id=post.id, comment_id=comment.id), _row(world, NOTIF_FOLLOW)]
    rows += [_row(world, kind, post_id=_watched(world, kind).id)  # one post each, as a post is listed once
             for kind in (NOTIF_USER, NOTIF_COMMUNITY, NOTIF_TOPIC, NOTIF_FEED)]
    rows += [_row(world, kind) for kind in WITHOUT_ACTIVITY if kind != NOTIF_MESSAGE] + [_message(world)]
    items = _all(world)
    assert [item['notification'] for item in items] == [_address(world, row) for row in reversed(rows)]
    assert [item['notificationKind'] for item in items] == [KINDS[row.notif_type] for row in reversed(rows)]


def test_a_kind_no_list_names_is_left_out(world):
    _row(world, 998)
    assert _all(world) == []


def test_the_actor_defines_the_kind_term(world):
    response = world['client'].get(world['me'].public_url(), headers={'Accept': 'application/activity+json'})
    terms = [part for part in response.get_json()['@context'] if isinstance(part, dict) and 'notifications' in part]
    assert terms[0]['notificationKind'] == {'@id': 'c2s:notificationKind'}


def _watched(world, kind):
    """A post by the other person that the owner's bell of this kind would announce."""
    post = make_post(world['community'], world['other'], ap_id=f'https://test.piefed.local/post/nk{kind}')
    db.session.commit()
    return post


@pytest.mark.parametrize('kind', [NOTIF_USER, NOTIF_COMMUNITY, NOTIF_TOPIC, NOTIF_FEED])
def test_a_watched_new_post_is_its_create(world, kind):
    post = _watched(world, kind)
    row = _row(world, kind, post_id=post.id)
    [item] = _all(world)
    assert item['type'] == 'Create' and item['id'] == create_activity_of(post)['id']
    assert (item['notification'], item['unread']) == (_address(world, row), True)


def _message(world, **columns):
    """A notification of a real direct message from the other person."""
    conversation = make_conversation(world['other'], world['me'])
    message = make_chat_message(world['other'], world['me'], f'https://test.piefed.local/chat/nk{conversation.id}')
    message.conversation_id = conversation.id
    db.session.commit()
    return _row(world, NOTIF_MESSAGE, message_id=message.id, **columns)


def test_a_message_is_an_object_with_the_websites_text_and_link(world):
    row = _message(world, title='New message from someone', url='/chat/1')
    [item] = _all(world)
    assert (item['type'], item['name'], item['url'], item['notificationKind']) == (
        'Object', 'New message from someone', 'https://test.piefed.local/chat/1', 'message')
    assert item['notification'] == _address(world, row)


def test_a_message_the_owner_may_not_read_is_left_out(world):
    _row(world, NOTIF_MESSAGE, message_id=2 ** 31 - 1)
    assert _all(world) == []


@pytest.mark.parametrize('kind', [kind for kind in WITHOUT_ACTIVITY if kind != NOTIF_MESSAGE])
def test_any_other_kind_is_an_object_with_the_websites_text_and_link(world, kind):
    row = _row(world, kind, title='You have been banned from somewhere', url='/chat/ban_from_mod/1/2', read=True)
    [item] = _all(world)
    assert item == {'id': _address(world, row), 'type': 'Object', 'name': 'You have been banned from somewhere',
                    'url': 'https://test.piefed.local/chat/ban_from_mod/1/2', 'published': item['published'],
                    'notificationKind': WITHOUT_ACTIVITY[kind], 'notification': _address(world, row)}


def test_an_absolute_link_is_kept_and_none_is_left_out(world):
    _row(world, NOTIF_REMINDER, url='https://elsewhere.example/thing')
    _row(world, NOTIF_ANSWER, title=None, url=None)
    unlinked, linked = _all(world)
    assert linked['url'] == 'https://elsewhere.example/thing'
    assert 'url' not in unlinked and unlinked['name'] == ''


def test_a_kind_without_a_form_needs_no_author(world):
    row = _row(world, NOTIF_REGISTRATION, author=None)
    assert [item['notification'] for item in _all(world)] == [_address(world, row)]


def test_a_muted_author_or_a_hidden_row_is_left_out_of_every_kind(world):
    _row(world, NOTIF_BAN)
    mute_user(world['other'].id, True, 0, SRC_API, Authorised(world['me']))
    assert _all(world) == []
    with patch.object(gate, 'hidden_notifications', side_effect=lambda rows: [True for _ in rows]):
        _row(world, NOTIF_REMINDER, author=None)
        assert _all(world) == []


def test_a_watched_post_the_owner_may_no_longer_read_is_left_out(world):
    _row(world, NOTIF_COMMUNITY, post_id=2 ** 31 - 1)
    assert _all(world) == []


def test_the_unread_count_counts_every_kind_listed(world):
    _row(world, NOTIF_BAN)
    _row(world, NOTIF_REMINDER, author=None)
    _row(world, NOTIF_NEW_MOD, read=True)
    _row(world, 998)
    assert unread_notifications_count(world['me']) == 2


@pytest.fixture
def subscribed(world):
    """A push subscription of the owner's that asks for every kind, with its Mastodon alerts off."""
    registered, _secret = tokens.register_app('PushClient', ['https://app.example/cb'], 'read push', None)
    access, _refresh = tokens.issue_token(registered, world['me'], 'read push')
    subscription = PushSubscription(token_id=tokens.token_for(access).id, user_id=world['me'].id,
                                    endpoint='https://push.example/up', p256dh=UA_PUBLIC, auth=AUTH,
                                    alerts={'mention': False, 'follow': False, 'piefed': True}, policy='all')
    db.session.add(subscription)
    db.session.commit()
    return subscription


def _payloads(*rows) -> list[dict]:
    """What is pushed for `rows`."""
    with patch.object(delivery.webpush, 'send', return_value=201) as send:
        delivery.deliver([row.id for row in rows])
    return [json.loads(call.args[3]) for call in send.call_args_list]


def test_a_piefed_subscription_is_sent_every_kind_named_by_its_kind(world, subscribed):
    ban, reminder = _row(world, NOTIF_BAN), _row(world, NOTIF_REMINDER, author=None)
    follow = _row(world, NOTIF_FOLLOW)  # its Mastodon alert is off, but `piefed` asks for every kind
    sent = _payloads(ban, reminder, follow)
    assert [(body['notification_id'], body['notification_type'], body['piefed_kind']) for body in sent] == [
        (str(ban.id), 'ban', 'ban'), (str(reminder.id), 'reminder', 'reminder'),
        (str(follow.id), 'follow', 'follow')]
    assert sent[0]['body'] == 'Something happened' and sent[1]['title'] == ''


def test_a_kind_with_no_mastodon_form_is_pushed_naming_nobody(world, subscribed):
    """As in the collection: a ban does not name the moderator, nor a report who reported."""
    sent = _payloads(_row(world, NOTIF_BAN), _row(world, NOTIF_REPORT), _row(world, NOTIF_FOLLOW))
    assert [(body['piefed_kind'], body['title'], body['icon']) for body in sent[:2]] == [('ban', '', ''), ('report', '', '')]
    assert sent[2]['title'] == world['other'].display_name(), 'a follow still names who followed'


def test_a_subscription_without_piefed_is_sent_what_it_was(world, subscribed):
    subscribed.alerts = {'mention': True}
    db.session.commit()
    post = _post(world)
    comment = _comment(world, post)
    reply = _row(world, NOTIF_REPLY, post_id=post.id, comment_id=comment.id)
    sent = _payloads(_row(world, NOTIF_BAN), reply)
    assert [(body['notification_type'], body['piefed_kind']) for body in sent] == [('mention', 'reply')]


def test_what_the_list_leaves_out_is_not_pushed_to_piefed_either(world, subscribed):
    muted = _row(world, NOTIF_BAN)
    mute_user(world['other'].id, True, 0, SRC_API, Authorised(world['me']))
    assert _payloads(muted, _row(world, 998)) == []


def test_a_new_row_of_any_named_kind_is_queued(world, subscribed):
    with patch.object(delivery, 'queue_push') as queued:
        ban = _row(world, NOTIF_BAN)
        _row(world, 998)
    assert [call.args[0] for call in queued.call_args_list] == [[ban.id]]


def _subscribe(world, alerts, method='post'):
    body = {'subscription': {'endpoint': ENDPOINT, 'keys': {'p256dh': UA_PUBLIC, 'auth': AUTH}},
            'data': {'alerts': alerts, 'policy': 'all'}}
    return getattr(world['client'], method)('/api/v1/push/subscription', json=body,
                                            headers={'Authorization': f"Bearer {world['push']}"})


@pytest.fixture
def pusher(world, monkeypatch):
    """The world with a token that may subscribe to pushes."""
    monkeypatch.setattr(delivery.webpush, 'is_invalid_get_request_uri', lambda uri: False)  # no DNS in a test
    registered, _secret = tokens.register_app('PushClient', ['https://app.example/cb'], 'read push', None)
    world['push'], _refresh = tokens.issue_token(registered, world['me'], 'read push')
    return world


def test_piefed_is_kept_once_asked_and_answered(pusher):
    response = _subscribe(pusher, {'mention': True, 'piefed': 'true'})
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()['alerts']['piefed'] is True
    assert PushSubscription.query.one().alerts['piefed'] is True
    changed = _subscribe(pusher, {'piefed': False}, method='put')
    assert changed.get_json()['alerts']['piefed'] is False
    read = pusher['client'].get('/api/v1/push/subscription', headers={'Authorization': f"Bearer {pusher['push']}"})
    assert read.get_json()['alerts']['piefed'] is False


def test_a_mastodon_apps_subscription_answers_without_piefed(pusher):
    response = _subscribe(pusher, {'mention': True})
    assert 'piefed' not in response.get_json()['alerts']


def _conversation_of(world, row) -> str:
    """The conversation the message of `row` is in, as the owner's conversations collection names it."""
    message = db.session.get(ChatMessage, row.targets['message_id'])
    return conversation_url(world['me'], message.conversation_id)


def test_a_pushed_message_names_its_conversation_and_its_read_position(world, subscribed):
    """P1: the addresses the conversations collection and its items give."""
    row = _message(world)
    [body] = _payloads(row)
    conversation = _conversation_of(world, row)
    assert conversation.startswith(f"{world['me'].public_url()}/conversations/")
    assert (body['piefed_conversation'], body['piefed_message']) == (
        conversation, f"{conversation}#{row.targets['message_id']}")
    assert message_item(world['me'], db.session.get(ChatMessage, row.targets['message_id']))['message'] == \
        body['piefed_message']


def test_a_subscription_without_piefed_is_told_the_conversation_too(world, subscribed):
    """P2: like `piefed_kind`, to every subscription."""
    subscribed.alerts = {'mention': True}
    db.session.commit()
    row = _message(world)
    [body] = _payloads(row)
    assert body['piefed_conversation'] == _conversation_of(world, row)


def test_other_kinds_and_a_message_not_found_name_no_conversation(world, subscribed):
    """P2: a reply carries neither; nor would a message whose row is gone, which the gate keeps from being pushed."""
    post = _post(world)
    reply = _row(world, NOTIF_REPLY, post_id=post.id, comment_id=_comment(world, post).id)
    [body] = _payloads(reply)
    assert 'piefed_conversation' not in body and 'piefed_message' not in body
    for gone in (_row(world, NOTIF_MESSAGE, message_id=2 ** 31 - 1), _row(world, NOTIF_MESSAGE)):
        assert 'piefed_conversation' not in json.loads(delivery.message(gone, 'https://test.piefed.local'))
    assert _payloads(_row(world, NOTIF_MESSAGE, message_id=2 ** 31 - 1)) == []


def test_a_message_outside_a_conversation_or_to_a_person_gone_names_none(world, subscribed):
    """P2: an old message row with no conversation, or a notification whose person is gone, carries neither."""
    row = _message(world)
    message = db.session.get(ChatMessage, row.targets['message_id'])
    message.conversation_id = None
    db.session.commit()
    assert 'piefed_conversation' not in json.loads(delivery.message(row, 'https://test.piefed.local'))
    orphan = Notification(title='x', url='/n/1', user_id=2 ** 31 - 1, notif_type=NOTIF_MESSAGE,
                          targets={'message_id': message.id})
    assert 'piefed_conversation' not in json.loads(delivery.message(orphan, 'https://test.piefed.local'))
