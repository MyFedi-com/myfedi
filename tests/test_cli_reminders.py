"""`flask reminders` (app/cli.py), run inside send-queue's minute: each reminder that is due becomes a notification for
its owner (type 1 a post, type 2 a comment) and is deleted; a reminder of any other type is deleted without one.
"""
from datetime import timedelta

import pytest

from app import cli, db
from app.constants import NOTIF_REMINDER
from app.models import Notification, Reminder, User, utcnow
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_user


@pytest.fixture
def world(app, db_session):
    """(owner, their post, a comment on it)."""
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'founder', local=True)
    owner = make_user(instance, 'owner', local=True)
    owner.unread_notifications = 0
    community = make_community('general')
    post = make_post(community, owner, None, title='Read this later')
    reply = make_post_reply(post, owner, body='a comment')
    db.session.commit()
    cli.register(app)
    return owner, post, reply


def remind(owner, kind, destination, due=True):
    db.session.add(Reminder(user_id=owner.id, reminder_type=kind, reminder_destination=destination,
                            remind_at=utcnow() + (timedelta(minutes=-1) if due else timedelta(hours=1))))
    db.session.commit()


def run(app):
    result = app.test_cli_runner().invoke(args=['reminders'])
    assert result.exception is None, result.exception
    db.session.expire_all()


def test_a_due_post_reminder_becomes_a_notification(app, world):
    owner, post, reply = world
    remind(owner, 1, post.id)

    run(app)

    notification = Notification.query.one()
    assert notification.title == 'Reminder: Read this later' and notification.url == f'/post/{post.id}'
    assert notification.notif_type == NOTIF_REMINDER and notification.targets == {'gen': '0', 'post_id': post.id}
    assert db.session.get(User, owner.id).unread_notifications == 1
    assert Reminder.query.count() == 0


def test_a_due_comment_reminder_links_to_the_comment(app, world):
    owner, post, reply = world
    remind(owner, 2, reply.id)

    run(app)

    notification = Notification.query.one()
    assert notification.title == 'Reminder: comment on Read this later'
    assert notification.url == f'/post/{post.id}/comment/{reply.id}'
    assert notification.targets == {'gen': '0', 'comment_id': reply.id}


def test_a_reminder_of_an_unknown_type_is_dropped_without_a_notification(app, world):
    owner, post, reply = world
    remind(owner, 7, post.id)

    run(app)

    assert Notification.query.count() == 0 and Reminder.query.count() == 0
    assert db.session.get(User, owner.id).unread_notifications == 0


def test_a_reminder_not_yet_due_waits(app, world):
    owner, post, reply = world
    remind(owner, 1, post.id, due=False)

    run(app)

    assert Notification.query.count() == 0 and Reminder.query.count() == 1
