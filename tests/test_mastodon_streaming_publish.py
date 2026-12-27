"""What the web app and Celery tell the streaming server: each event by id, after its commit, only while streaming is
on, and nothing that a rollback undid.
"""
import json

import pytest

from app import db
from app.constants import NOTIF_FOLLOW, NOTIF_REPORT
from app.connections import dispatch
from app.mastodon import ids
from app.mastodon.streaming import publish
from app.models import Notification, post_stored_hooks
from tests.factories import make_chat_message, make_community, make_conversation, make_post, make_post_reply, \
    make_user


@pytest.fixture
def heard(app, db_session, redis_double, monkeypatch):
    """Turns streaming on and gives a function that reads the events published since it was last called, as the
    streaming server would read them off the channel.
    """
    monkeypatch.setitem(app.config, 'STREAMING_URL', 'wss://{domain}')
    channel = redis_double.pubsub()
    channel.subscribe(publish.CHANNEL)
    channel.get_message()   # the subscription's own confirmation

    def read():
        events = []
        while (message := channel.get_message()) is not None:
            events.append(json.loads(message['data']))
        return events
    return read


@pytest.fixture
def people(api_baseline, heard):
    author, reader = make_user(None, 'pubauthor', local=True), make_user(None, 'pubreader', local=True)
    community = make_community('pubplace')
    post = make_post(community, author, ap_id='https://piefed.example/post/pub1')
    heard()   # drop what making these rows told
    return {'author': author, 'reader': reader, 'post': post}


def test_a_new_comment_is_told_after_its_commit(heard, people):
    reply = make_post_reply(people['post'], people['reader'])
    assert {'event': 'status', 'kind': 'reply', 'id': reply.id} in heard()


def test_nothing_is_told_before_the_commit_or_after_a_rollback(heard, people):
    reply = make_post_reply(people['post'], people['reader'])
    heard()
    reply.edited_at = reply.posted_at
    db.session.flush()
    assert heard() == []
    db.session.rollback()
    db.session.commit()
    assert heard() == []


def test_a_savepoint_waits_for_the_outer_commit(heard, people):
    post = people['post']
    with db.session.begin_nested():
        post.edited_at = post.posted_at
    assert heard() == []
    db.session.commit()
    assert heard() == [{'event': 'edit', 'kind': 'post', 'id': post.id}]


def test_a_savepoints_rollback_keeps_the_outer_transactions_events(heard, people):
    post = people['post']
    post.edited_at = post.posted_at
    db.session.flush()
    savepoint = db.session.begin_nested()
    db.session.delete(Notification.query.first() or _a_notification(people))   # not a status: tells nothing
    db.session.flush()
    savepoint.rollback()
    db.session.commit()
    assert heard() == [{'event': 'edit', 'kind': 'post', 'id': post.id}]


def _a_notification(people):
    row = Notification(user_id=people['author'].id, author_id=people['reader'].id, notif_type=NOTIF_REPORT,
                       title='x', url='/x')
    db.session.add(row)
    db.session.flush()
    return row


def test_an_edit_a_deletion_and_a_removal_are_told(heard, people):
    post, reply = people['post'], make_post_reply(people['post'], people['reader'])
    heard()
    post.edited_at = post.posted_at
    db.session.commit()
    assert heard() == [{'event': 'edit', 'kind': 'post', 'id': post.id}]
    reply_id = ids.status_id(reply)
    reply.deleted = True
    db.session.commit()
    assert heard() == [{'event': 'delete', 'status_id': reply_id}]
    post_id = ids.status_id(post)
    db.session.delete(reply)
    db.session.delete(post)
    db.session.commit()
    assert {'event': 'delete', 'status_id': post_id} in heard()


def test_an_edit_of_a_deleted_status_tells_nothing(heard, people):
    """It would be a status.update of something gone. A repeated delete is harmless, because the server sends one only
    where the status was sent, and once.
    """
    post = people['post']
    post.deleted = True
    db.session.commit()
    heard()
    post.edited_at = post.posted_at
    db.session.commit()
    assert heard() == []


def test_notifications_apps_are_shown_and_chat_messages_are_told(heard, people):
    shown = Notification(user_id=people['author'].id, author_id=people['reader'].id, notif_type=NOTIF_FOLLOW,
                         title='followed', url='/u/x')
    unshown = Notification(user_id=people['author'].id, author_id=people['reader'].id, notif_type=NOTIF_REPORT,
                           title='reported', url='/u/x')
    db.session.add_all([shown, unshown])
    db.session.commit()
    make_conversation(people['author'], people['reader'])
    message = make_chat_message(people['author'], people['reader'], 'https://piefed.example/chat/1')
    events = heard()
    assert {'event': 'notification', 'user_id': people['author'].id, 'id': shown.id} in events
    assert not any(item.get('id') == unshown.id and item['event'] == 'notification' for item in events)
    assert {'event': 'chat', 'id': message.id} in events


def test_a_post_is_told_when_published_and_when_stored_unless_backfilled(heard, people):
    post = people['post']
    heard()
    dispatch.post_published(post)
    assert heard() == [{'event': 'status', 'kind': 'post', 'id': post.id}]
    assert publish._post_stored in post_stored_hooks
    publish._post_stored(post, post.community, backfill=True)
    assert heard() == []
    publish._post_stored(post, post.community, backfill=False)
    assert heard() == [{'event': 'status', 'kind': 'post', 'id': post.id}]


def test_streaming_off_tells_nothing(heard, people, app, monkeypatch):
    monkeypatch.setitem(app.config, 'STREAMING_URL', '')
    make_post_reply(people['post'], people['reader'])
    publish.post_published(people['post'])
    assert heard() == []


def test_a_redis_failure_is_logged_and_the_write_stands(heard, people, monkeypatch, caplog):
    def broken():
        raise ConnectionError('redis is away')
    monkeypatch.setattr('app.utils.get_redis_connection', broken)
    reply = make_post_reply(people['post'], people['reader'])
    assert reply.id is not None and 'not published: redis is away' in caplog.text

