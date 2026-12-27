"""A person's notifications and private messages in Lemmy 1.0's API. PieFed's notifications and the messages received
are merged into one list, newest first, and paged by cursor. A message is told apart by its negative id, so marking one
read marks the right row.
"""
from datetime import timedelta

import pytest

from app import db
from app.constants import NOTIF_COMMUNITY, NOTIF_MENTION, NOTIF_REPLY
from app.models import ChatMessage, Notification, utcnow
from tests.factories import make_community, make_conversation, make_post, make_post_reply, make_user
from tests.lemmy_v4_client import call, refused

PAGED = 'PagedResponse<NotificationView>'


@pytest.fixture
def inbox(lemmy_v4):
    """The shared world with three notifications (a reply, a mention, a new post) and one private message, a minute
    apart.
    """
    person, other = lemmy_v4['person'], make_user(None, 'lemmyfoursender', local=True)
    person.created = other.created = utcnow() - timedelta(days=60)  # an account too new may not send messages
    community = make_community('lemmyfourinbox')
    post = make_post(community, person, ap_id='https://test.piefed.local/post/fourinbox')
    reply = make_post_reply(post, other)
    now = utcnow()

    def notify(notif_type, subtype, targets, minutes):
        row = Notification(title='n', url='/', user_id=person.id, author_id=other.id, notif_type=notif_type,
                           subtype=subtype, targets=targets, created_at=now - timedelta(minutes=minutes))
        db.session.add(row)
        db.session.commit()
        return row
    rows = {'reply': notify(NOTIF_REPLY, 'new_reply_on_followed_comment',
                            {'post_id': post.id, 'comment_id': reply.id}, 4),
            'mention': notify(NOTIF_MENTION, 'post_mention', {'post_id': post.id}, 3),
            'subscribed': notify(NOTIF_COMMUNITY, 'new_post_in_followed_community',
                                 {'post_id': post.id, 'community_id': community.id}, 2)}
    conversation = make_conversation(other, person)
    message = ChatMessage(sender_id=other.id, recipient_id=person.id, body='hello', conversation_id=conversation.id,
                          created_at=now - timedelta(minutes=1))
    db.session.add(message)
    db.session.commit()
    return {**lemmy_v4, 'other': other, 'post': post, 'reply': reply, 'rows': rows, 'message': message}


def _kinds(body) -> list[str]:
    return [item['notification']['kind'] for item in body['items']]


def test_the_notifications_and_messages_merged_newest_first(inbox):
    body = call(inbox, 'get', '/account/notification/list', model=PAGED)
    assert _kinds(body) == ['private_message', 'subscribed', 'mention', 'reply']
    message, subscribed, mention, reply = body['items']
    assert message['notification']['id'] == -inbox['message'].id and message['data']['private_message']['content'] \
        == 'hello'
    assert subscribed['data']['type_'] == mention['data']['type_'] == 'post'
    assert reply['data']['type_'] == 'comment' and reply['notification']['comment_id'] == inbox['reply'].id
    assert 'next_page' not in body


@pytest.mark.parametrize('kind, listed', [('reply', ['reply']), ('mention', ['mention']),
                                          ('subscribed', ['subscribed']), ('private_message', ['private_message']),
                                          ('mod_action', [])])
def test_one_kind(inbox, kind, listed):
    assert _kinds(call(inbox, 'get', '/account/notification/list', {'type_': kind}, PAGED)) == listed


def test_a_list_pages_by_cursor(inbox):
    first = call(inbox, 'get', '/account/notification/list', {'limit': 3}, PAGED)
    assert _kinds(first) == ['private_message', 'subscribed', 'mention'] and first['next_page']
    second = call(inbox, 'get', '/account/notification/list', {'limit': 3, 'page_cursor': first['next_page']}, PAGED)
    assert _kinds(second) == ['reply'] and 'next_page' not in second
    walked, cursor = [], None  # one at a time, so that a page ends on a message and one on a notification
    for _ in range(5):
        page = call(inbox, 'get', '/account/notification/list', {'limit': 1, **({'page_cursor': cursor} if cursor
                                                                                 else {})}, PAGED)
        walked += _kinds(page)
        cursor = page.get('next_page')
        if cursor is None:
            break
    assert walked == ['private_message', 'subscribed', 'mention', 'reply'] and cursor is None
    for cursor in ('2', 'a_b_c', '1_2'):
        assert refused(inbox, 'get', '/account/notification/list', {'page_cursor': cursor}) == \
            'couldnt_parse_pagination_token'


def test_unread_and_by_creator(inbox):
    inbox['rows']['mention'].read = True
    db.session.commit()
    assert _kinds(call(inbox, 'get', '/account/notification/list', {'unread_only': 'true'}, PAGED)) == \
        ['private_message', 'subscribed', 'reply']
    stranger = make_user(None, 'lemmyfourstranger', local=True)
    assert call(inbox, 'get', '/account/notification/list', {'creator_id': stranger.id}, PAGED) == {'items': []}
    assert len(call(inbox, 'get', '/account/notification/list', {'creator_id': inbox['other'].id}, PAGED)['items']) == 4


def test_what_the_person_may_not_see_now_is_left_out(inbox, monkeypatch):
    inbox['rows']['reply'].targets = {'post_id': inbox['post'].id, 'comment_id': 999999}
    db.session.commit()
    assert _kinds(call(inbox, 'get', '/account/notification/list', model=PAGED)) == \
        ['private_message', 'subscribed', 'mention']
    monkeypatch.setattr('app.lemmy.v4.inbox.hidden_notifications', lambda rows: [True] * len(rows))
    assert _kinds(call(inbox, 'get', '/account/notification/list', model=PAGED)) == ['private_message']


def test_a_deleted_post_is_left_out(inbox):
    inbox['post'].deleted = True
    db.session.commit()
    assert 'subscribed' not in _kinds(call(inbox, 'get', '/account/notification/list', model=PAGED))


@pytest.mark.parametrize('query', [{'type_': 'everything'}, {'creator_id': 'x'}])
def test_a_list_asked_for_wrongly_is_refused(inbox, query):
    assert refused(inbox, 'get', '/account/notification/list', query) == 'invalid_request'


def test_the_unread_count_and_marking_read(inbox):
    assert call(inbox, 'get', '/account/unread_counts', model='UnreadCountsResponse')['notification_count'] == 4
    call(inbox, 'post', '/account/notification/mark_as_read', {'notification_id': inbox['rows']['reply'].id,
                                                               'read': True})
    call(inbox, 'post', '/account/notification/mark_as_read', {'notification_id': -inbox['message'].id,
                                                               'read': True})
    assert db.session.get(Notification, inbox['rows']['reply'].id).read is True
    assert db.session.get(ChatMessage, inbox['message'].id).read is True
    assert call(inbox, 'get', '/account/unread_counts', model='UnreadCountsResponse')['notification_count'] == 2
    call(inbox, 'post', '/account/notification/mark_as_read/all')
    assert call(inbox, 'get', '/account/unread_counts', model='UnreadCountsResponse')['notification_count'] == 0
    for body in ({'notification_id': True, 'read': True}, {'notification_id': 1}, {}):
        assert refused(inbox, 'post', '/account/notification/mark_as_read', body) == 'invalid_request'


def test_someone_elses_notification_is_not_found(inbox):
    elsewhere = Notification(title='n', url='/', user_id=inbox['other'].id, author_id=inbox['person'].id,
                             notif_type=NOTIF_REPLY, subtype='new_reply_on_followed_comment',
                             targets={'post_id': inbox['post'].id, 'comment_id': inbox['reply'].id})
    db.session.add(elsewhere)
    db.session.commit()
    assert refused(inbox, 'post', '/account/notification/mark_as_read', {'notification_id': elsewhere.id,
                                                                         'read': True}, status=404) == 'not_found'


def test_a_message_is_sent_edited_reported_and_deleted(inbox):
    sent = call(inbox, 'post', '/private_message', {'content': 'hi there', 'recipient_id': inbox['other'].id},
                'PrivateMessageResponse')
    message_id = sent['private_message_view']['private_message']['id']
    edited = call(inbox, 'put', '/private_message', {'private_message_id': message_id, 'content': 'hi again'},
                  'PrivateMessageResponse')
    assert edited['private_message_view']['private_message']['content'] == 'hi again'
    report = call(inbox, 'post', '/private_message/report', {'private_message_id': inbox['message'].id,
                                                             'reason': 'spam'}, 'PrivateMessageReportResponse')
    assert report['private_message_report_view']['private_message_report']['reason'] == 'spam'
    deleted = call(inbox, 'delete', '/private_message', {'private_message_id': message_id, 'deleted': True},
                   'PrivateMessageResponse')
    assert deleted['private_message_view']['private_message']['deleted'] is True
