"""Direct messages from a Mastodon app, bridged to PieFed's chat. A `direct` status to one person is a chat message,
sent through the web chat's own send. A chat message reads as a `direct` status (its id below 2**32, where no post's or
comment's is), with its conversation as the thread. /api/v1/conversations lists the chats, and a message is a `mention`
notification.
"""
from datetime import datetime
from unittest.mock import patch

import pytest

from app import db
from app.chat import membership
from app.mastodon import ids
from app.models import ChatMessage, Conversation, Post
from app.oauth_server import tokens
from tests.factories import make_community, make_follow, make_post, make_user, make_user_block


@pytest.fixture
def world(app, api_baseline):
    """Two friends who follow each other, and a stranger. The accounts are verified and old, as the chat's rules for new
    accounts expect, and nothing is sent to the event stream.
    """
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read write follow push', None)
    me, friend, stranger = (make_user(None, name, local=True, with_keys=True)
                            for name in ('chatme', 'chatfriend', 'chatstranger'))
    for person in (me, friend, stranger):
        person.verified, person.created = True, person.created.replace(year=2020)
    make_follow(me, friend)
    make_follow(friend, me)
    db.session.commit()
    tokens_of = {}
    for person in (me, friend, stranger):
        access, _refresh = tokens.issue_token(registered, person, 'read write follow push')
        tokens_of[person.user_name] = access
    with patch('app.chat.util.publish_sse_event'):
        yield {'me': me, 'friend': friend, 'stranger': stranger, 'tokens': tokens_of, 'client': app.test_client()}


def _call(world, method, path, who='me', **kwargs):
    token = world['tokens'][world[who].user_name]
    return getattr(world['client'], method)(path, headers={'Authorization': f'Bearer {token}'}, **kwargs)


def _direct(world, text, who='me', **extra):
    response = _call(world, 'post', '/api/v1/statuses', who, json={'status': text, 'visibility': 'direct', **extra})
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def test_a_direct_status_to_one_person_is_a_chat_message(world):
    status = _direct(world, '@chatfriend Lunch tomorrow?')
    [message] = ChatMessage.query.filter_by(sender_id=world['me'].id).all()
    assert message.recipient_id == world['friend'].id and message.body == 'Lunch tomorrow?'
    assert status['id'] == str(message.id) and int(status['id']) < 2 ** 32
    assert status['visibility'] == 'direct' and 'Lunch tomorrow?' in status['content']
    assert status['account']['id'] == str(world['me'].id)
    assert [mention['id'] for mention in status['mentions']] == [str(world['friend'].id)]
    assert Post.query.filter_by(user_id=world['me'].id).count() == 0


def test_a_remote_style_mention_and_a_reply_into_the_chat(world):
    first = _direct(world, '@chatfriend@test.piefed.local Are you coming?')
    answer = _direct(world, '@chatme Yes!', who='friend', in_reply_to_id=first['id'])
    conversation = db.session.get(Conversation, int(db.session.get(ChatMessage, int(first['id'])).conversation_id))
    assert db.session.get(ChatMessage, int(answer['id'])).conversation_id == conversation.id
    assert answer['in_reply_to_id'] == first['id'] and answer['in_reply_to_account_id'] == str(world['me'].id)


def test_a_chat_message_reads_as_a_status_with_its_conversation_as_its_thread(world):
    one = _direct(world, '@chatfriend one')
    two = _direct(world, '@chatme two', who='friend', in_reply_to_id=one['id'])
    three = _direct(world, '@chatfriend three', in_reply_to_id=two['id'])
    read = _call(world, 'get', f"/api/v1/statuses/{two['id']}", 'friend').get_json()
    assert read['id'] == two['id'] and read['visibility'] == 'direct'
    context = _call(world, 'get', f"/api/v1/statuses/{two['id']}/context").get_json()
    assert [s['id'] for s in context['ancestors']] == [one['id']]
    assert [s['id'] for s in context['descendants']] == [three['id']]
    assert _call(world, 'get', f"/api/v1/statuses/{two['id']}", 'stranger').status_code == 404
    assert _call(world, 'get', f"/api/v1/statuses/{two['id']}/context", 'stranger').status_code == 404
    assert _call(world, 'get', '/api/v1/statuses/4000000000').status_code == 404


def test_conversations_list_the_chats(world):
    one = _direct(world, '@chatfriend first')
    two = _direct(world, '@chatme second', who='friend', in_reply_to_id=one['id'])
    [conversation] = _call(world, 'get', '/api/v1/conversations').get_json()
    assert [account['id'] for account in conversation['accounts']] == [str(world['friend'].id)]
    assert conversation['last_status']['id'] == two['id'] and conversation['unread'] is True
    read = _call(world, 'post', f"/api/v1/conversations/{conversation['id']}/read")
    assert read.status_code == 200 and read.get_json()['unread'] is False
    assert db.session.get(ChatMessage, int(two['id'])).read is True
    assert _call(world, 'get', '/api/v1/conversations', 'stranger').get_json() == []
    assert _call(world, 'post', f"/api/v1/conversations/{conversation['id']}/read", 'stranger').status_code == 404
    hidden = _call(world, 'delete', f"/api/v1/conversations/{conversation['id']}")
    assert hidden.status_code == 200 and hidden.get_json() == {}
    assert _call(world, 'get', '/api/v1/conversations').get_json() == []
    assert membership.member(int(conversation['id']), world['me'].id).hidden is True
    assert _call(world, 'delete', '/api/v1/conversations/999999', 'stranger').status_code == 404


def test_a_message_is_a_mention_notification(world):
    status = _direct(world, '@chatfriend ping')
    notifications = _call(world, 'get', '/api/v1/notifications', 'friend').get_json()
    [mention] = [n for n in notifications if n['type'] == 'mention']
    assert mention['status']['id'] == status['id'] and mention['account']['id'] == str(world['me'].id)


def test_ones_own_message_is_deleted(world):
    status = _direct(world, '@chatfriend oops')
    assert _call(world, 'delete', f"/api/v1/statuses/{status['id']}", 'friend').status_code == 404
    deleted = _call(world, 'delete', f"/api/v1/statuses/{status['id']}")
    assert deleted.status_code == 200 and deleted.get_json()['id'] == status['id']
    assert db.session.get(ChatMessage, int(status['id'])).deleted is True
    assert _call(world, 'get', f"/api/v1/statuses/{status['id']}", 'friend').status_code == 404


@pytest.mark.parametrize('text, extra, status', [
    ('Nobody named', {}, 422),
    ('@chatfriend @chatstranger two people', {}, 422),
    ('@chatme only myself', {}, 422),
    ('@nobodyhere hello', {}, 404),
    ('@chatfriend reply to nothing', {'in_reply_to_id': '4000000000'}, 404),
    ('@chatfriend with a poll', {'poll': {'options': ['A', 'B'], 'expires_in': 3600}}, 422),
], ids=['no-one', 'two', 'oneself', 'nobody', 'no-parent', 'poll'])
def test_what_cannot_be_a_message_is_refused(world, text, extra, status):
    response = _call(world, 'post', '/api/v1/statuses', json={'status': text, 'visibility': 'direct', **extra})
    assert response.status_code == status, response.get_data(as_text=True)
    assert ChatMessage.query.count() == 0


def test_a_blocked_person_is_not_messaged(world):
    make_user_block(world['friend'], world['me'])
    db.session.commit()
    response = _call(world, 'post', '/api/v1/statuses', json={'status': '@chatfriend hi', 'visibility': 'direct'})
    assert response.status_code == 403 and ChatMessage.query.count() == 0


def test_a_reply_into_a_chat_one_is_not_in_is_refused(world):
    status = _direct(world, '@chatfriend private')
    response = _call(world, 'post', '/api/v1/statuses', 'stranger',
                     json={'status': '@chatme butting in', 'visibility': 'direct', 'in_reply_to_id': status['id']})
    assert response.status_code == 404 and ChatMessage.query.count() == 1


def test_no_post_or_comment_has_an_id_below_two_to_the_thirty_second(world):
    """The ids below 2**32 are the chat's: a post claiming a time before 2000 still sorts at the start, above them."""
    post = make_post(make_community('chatids'), world['me'], ap_id='https://far.example/post/old')
    post.posted_at = datetime(1990, 1, 1)
    db.session.commit()
    assert int(ids.status_id(post)) >= 2 ** 32 and ids.find_status(ids.status_id(post)) == post


def test_one_who_left_a_conversation_reads_none_of_it(world):
    status = _direct(world, '@chatfriend still there?')
    conversation_id = db.session.get(ChatMessage, int(status['id'])).conversation_id
    membership.update_member(conversation_id, world['friend'].id, joined=False)
    assert _call(world, 'get', f"/api/v1/statuses/{status['id']}", 'friend').status_code == 404
    assert world['client'].get(f"/api/v1/statuses/{status['id']}").status_code == 404


def test_a_reply_into_a_chat_whose_other_member_blocked_one_is_refused(world):
    status = _direct(world, '@chatfriend before the block')
    make_user_block(world['friend'], world['me'])
    db.session.commit()
    response = _call(world, 'post', '/api/v1/statuses', json={'status': 'after', 'visibility': 'direct',
                                                              'in_reply_to_id': status['id']})
    assert response.status_code == 403 and ChatMessage.query.count() == 1


def test_a_message_of_mentions_alone_is_blank(world):
    response = _call(world, 'post', '/api/v1/statuses', json={'status': '@chatfriend', 'visibility': 'direct'})
    assert response.status_code == 422 and ChatMessage.query.count() == 0


def test_conversations_page_and_reading_one_leaves_the_others_notifications(world):
    make_follow(world['me'], world['stranger'])   # so the stranger's message is no request, and is notified
    db.session.commit()
    _direct(world, '@chatme from friend', who='friend')
    _direct(world, '@chatme from stranger', who='stranger')
    first = _call(world, 'get', '/api/v1/conversations', query_string={'limit': '1'})
    [newest] = first.get_json()
    assert 'max_id=' in first.headers['Link']
    [older] = _call(world, 'get', '/api/v1/conversations',
                    query_string={'limit': '1', 'max_id': newest['id']}).get_json()
    assert older['id'] != newest['id']
    _call(world, 'post', f"/api/v1/conversations/{newest['id']}/read")
    unread = [n for n in _call(world, 'get', '/api/v1/notifications').get_json() if n['type'] == 'mention']
    assert len(unread) == 2
    from app.models import Notification
    assert Notification.query.filter_by(user_id=world['me'].id, read=False).count() == 1
    assert _call(world, 'post', '/api/v1/conversations/x/read').status_code == 404


def test_a_conversation_id_past_the_chat_ids_and_a_message_deleted_twice_are_not_found(world):
    assert _call(world, 'post', '/api/v1/conversations/99999999999/read').status_code == 404
    status = _direct(world, '@chatfriend twice')
    assert _call(world, 'delete', f"/api/v1/statuses/{status['id']}").status_code == 200
    assert _call(world, 'delete', f"/api/v1/statuses/{status['id']}").status_code == 404
