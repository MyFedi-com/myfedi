"""Pixelfed's older chat API, /api/v1.1/direct/thread* and the same under /api/pixelfed/v1. A thread is the
conversation with one person. It uses the conversations API's helpers and the web chat's own send, and answers in
Pixelfed's older shapes.
"""
import io
from unittest.mock import patch

import pytest

from app import db
from app.chat import membership
from app.models import ChatMessage, Conversation, Notification
from app.oauth_server import tokens
from tests.factories import make_file, make_follow, make_user, make_user_block

PREFIXES = ['/api/v1.1/direct', '/api/pixelfed/v1/direct']


@pytest.fixture
def world(app, api_baseline):
    """Three people with tokens: me and friend, who follow each other, and a stranger. The accounts are old enough and
    verified, so they may send messages.
    """
    registered, _secret = tokens.register_app('Pixelfed', ['https://app.example/cb'], 'read write', None)
    me, friend, stranger = (make_user(None, name, local=True) for name in ('thme', 'thfriend', 'thstranger'))
    for person in (me, friend, stranger):
        person.verified, person.created = True, person.created.replace(year=2020)
    make_follow(me, friend)
    make_follow(friend, me)
    db.session.commit()
    headers = {}
    for person in (me, friend, stranger):
        access, _refresh = tokens.issue_token(registered, person, 'read write')
        headers[person.user_name] = {'Authorization': f'Bearer {access}'}
    with patch('app.chat.util.publish_sse_event'):
        yield {'me': me, 'friend': friend, 'stranger': stranger, 'client': app.test_client(), 'headers': headers}


def _call(world, method, path, who='me', **kwargs):
    return getattr(world['client'], method)(path, headers=world['headers'][world[who].user_name], **kwargs)


def _send(world, prefix, to='friend', who='me', text='hello'):
    return _call(world, 'post', f'{prefix}/thread/send', who, json={'to_id': world[to].id, 'message': text,
                                                                     'type': 'text'})


@pytest.mark.parametrize('prefix', PREFIXES)
def test_a_message_is_sent_and_read_back_in_its_thread(world, prefix):
    assert _call(world, 'get', f"{prefix}/thread?pid={world['friend'].id}").get_json()['messages'] == []
    sent = _send(world, prefix)
    assert sent.status_code == 200, sent.get_data(as_text=True)
    message = sent.get_json()
    assert (message['text'], message['isAuthor'], message['type'], message['media']) == ('hello', True, 'text', None)
    stored = db.session.get(ChatMessage, int(message['id']))
    assert stored.sender_id == world['me'].id and stored.recipient_id == world['friend'].id
    thread = _call(world, 'get', f"{prefix}/thread?pid={world['friend'].id}").get_json()
    assert thread['id'] == str(world['friend'].id) and [m['id'] for m in thread['messages']] == [message['id']]
    assert thread['isLocal'] is True and thread['conversation_id'] == str(stored.conversation_id)
    theirs = _call(world, 'get', f"{prefix}/thread?pid={world['me'].id}", who='friend').get_json()
    assert theirs['messages'][0]['isAuthor'] is False


def test_a_thread_pages_eight_at_a_time_back_and_since(world):
    prefix = PREFIXES[0]
    ids = [_send(world, prefix, text=f'message {n}').get_json()['id'] for n in range(10)]
    first = _call(world, 'get', f"{prefix}/thread?pid={world['friend'].id}").get_json()['messages']
    assert [m['id'] for m in first] == ids[::-1][:8]
    older = _call(world, 'get', f"{prefix}/thread?pid={world['friend'].id}&max_id={first[-1]['id']}").get_json()
    assert [m['id'] for m in older['messages']] == ids[1::-1]
    since = _call(world, 'get', f"{prefix}/thread?pid={world['friend'].id}&min_id={ids[7]}").get_json()
    assert [m['id'] for m in since['messages']] == [ids[9], ids[8]]
    assert _call(world, 'get', f"{prefix}/thread?pid={world['friend'].id}&max_id=x").status_code == 422


@pytest.mark.parametrize('pid', ['', 'abc', '99999999', 'me'])
def test_a_thread_with_nobody_is_not_found(world, pid):
    value = str(world['me'].id) if pid == 'me' else pid
    assert _call(world, 'get', f'{PREFIXES[0]}/thread?pid={value}').status_code == 404


@pytest.mark.parametrize('body', [{'message': ''}, {'message': 'x' * 6000}, {'message': 'hi', 'type': 'video'},
                                  {'message': 5}], ids=['empty', 'long', 'bad-type', 'not-text'])
def test_a_message_must_be_text(world, body):
    fields = {'to_id': world['friend'].id, 'type': 'text', **body}
    assert _call(world, 'post', f'{PREFIXES[0]}/thread/send', json=fields).status_code == 422
    assert _call(world, 'post', f'{PREFIXES[0]}/thread/send', json={'to_id': 0, 'message': 'x',
                                                                      'type': 'text'}).status_code == 404


def test_a_blocked_person_is_not_messaged(world):
    make_user_block(world['friend'], world['me'])
    assert _send(world, PREFIXES[0]).status_code == 403


def test_a_message_to_a_stranger_starts_a_request(world):
    response = _send(world, PREFIXES[1], to='stranger')
    assert response.status_code == 200
    conversation = Conversation.find_existing_conversation(recipient=world['stranger'], sender=world['me'])
    assert membership.member(conversation.id, world['stranger'].id).state == membership.REQUEST


def test_ones_own_message_is_deleted(world):
    prefix = PREFIXES[0]
    message = _send(world, prefix).get_json()
    assert _call(world, 'delete', f'{prefix}/thread/message', who='friend', json={'id': message['id']}) \
        .status_code == 404
    with patch('app.mastodon.pixelfed_direct.task_selector') as federated:
        assert _call(world, 'delete', f'{prefix}/thread/message', json={'id': message['id']}).get_json() == [200]
    assert federated.call_args.kwargs == {'message_id': int(message['id'])}
    assert db.session.get(ChatMessage, int(message['id'])).deleted is True
    assert _call(world, 'delete', f'{prefix}/thread/message', json={'id': message['id']}).status_code == 404
    assert _call(world, 'delete', f'{prefix}/thread/message', json={}).status_code == 404


def test_a_message_in_a_conversation_one_left_is_not_deleted(world):
    prefix = PREFIXES[0]
    message = _send(world, prefix).get_json()
    stored = db.session.get(ChatMessage, int(message['id']))
    membership.update_member(stored.conversation_id, world['me'].id, joined=False)
    assert _call(world, 'delete', f'{prefix}/thread/message', json={'id': message['id']}).status_code == 404


@pytest.mark.parametrize('prefix', PREFIXES)
def test_a_thread_is_muted_and_unmuted(world, prefix):
    assert _call(world, 'post', f'{prefix}/thread/mute', json={'id': world['friend'].id}).status_code == 404
    message = _send(world, prefix).get_json()
    conversation_id = db.session.get(ChatMessage, int(message['id'])).conversation_id
    assert _call(world, 'post', f'{prefix}/thread/mute', json={'id': world['friend'].id}).get_json() == [200]
    assert membership.member(conversation_id, world['me'].id).muted is True
    thread = _call(world, 'get', f"{prefix}/thread?pid={world['friend'].id}").get_json()
    assert thread['muted'] is True
    assert _call(world, 'post', f'{prefix}/thread/unmute', data={'id': world['friend'].id}).get_json() == [200]
    assert membership.member(conversation_id, world['me'].id).muted is False


def test_a_threads_messages_are_read_with_their_notifications(world):
    prefix = PREFIXES[0]
    first = _send(world, prefix, who='friend', to='me', text='one').get_json()
    second = _send(world, prefix, who='friend', to='me', text='two').get_json()
    unread = Notification.query.filter_by(user_id=world['me'].id, read=False, subtype='chat_message')
    assert unread.count() == 2
    read = _call(world, 'post', f'{prefix}/thread/read', json={'pid': world['friend'].id, 'sid': second['id']})
    assert read.get_json() == [second['id']]
    assert db.session.get(ChatMessage, int(first['id'])).read is False
    assert db.session.get(ChatMessage, int(second['id'])).read is True
    assert _call(world, 'post', f'{prefix}/thread/read', json={'pid': world['friend'].id,
                                                                'sid': first['id']}).get_json() == [first['id']]
    assert unread.count() == 0
    assert _call(world, 'post', f'{prefix}/thread/read', json={'pid': world['stranger'].id, 'sid': 1}).get_json() == []
    assert _call(world, 'post', f'{prefix}/thread/read', json={'pid': world['friend'].id, 'sid': 'x'}).get_json() == []


def test_a_photo_is_sent_with_its_words(world):
    prefix = PREFIXES[1]
    picture = make_file(file_path='app/static/media/posts/aa/thpic.png',
                        source_url='https://test.piefed.local/static/media/posts/aa/thpic.png')
    with patch('app.mastodon.pixelfed_direct.store_upload', return_value=picture):
        response = _call(world, 'post', f'{prefix}/thread/media', data={
            'to_id': world['friend'].id, 'message': 'look', 'file': (io.BytesIO(b'png'), 'thpic.png')},
            content_type='multipart/form-data')
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.get_json()
    assert body['type'] == 'photo' and body['url'].endswith('/thpic.png')
    stored = db.session.get(ChatMessage, int(body['id']))
    assert stored.body == 'look' and [file.id for file in stored.files] == [picture.id]


def test_a_photo_must_be_one_to_someone_who_may_be_messaged(world):
    prefix = PREFIXES[0]
    path = f'{prefix}/thread/media'
    assert _call(world, 'post', path, data={'to_id': 0}).status_code == 404
    assert _call(world, 'post', path, data={'to_id': world['friend'].id}).status_code == 422
    make_user_block(world['friend'], world['me'])
    blocked = _call(world, 'post', path, data={'to_id': world['friend'].id, 'file': (io.BytesIO(b'x'), 'x.png')},
                    content_type='multipart/form-data')
    assert blocked.status_code == 403


def test_a_photo_the_upload_refuses_is_refused(world):
    with patch('app.mastodon.pixelfed_direct.store_upload', return_value=({'error': 'not a picture'}, 422)):
        response = _call(world, 'post', f'{PREFIXES[0]}/thread/media', data={
            'to_id': world['friend'].id, 'file': (io.BytesIO(b'x'), 'x.png')}, content_type='multipart/form-data')
    assert response.status_code == 422
