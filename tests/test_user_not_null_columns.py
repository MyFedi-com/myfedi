"""User columns that code reads as plain values, and so must never be NULL.

Each is NOT NULL with a server default as well as a Python-side one: the ORM's default does not reach a row it did not
write.
"""
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import User
from tests.factories import make_instance, make_user


def test_user_verified_cannot_be_null(db_session):
    """A NULL would pass every `user.verified is False` guard, the API entry gate among them."""
    user = make_user(make_instance('remote.example'), 'someone', local=True)
    user.verified = None

    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


def test_user_verified_defaults_to_false_in_the_database(db_session):
    """Written with raw SQL, so only the server default can supply the value."""
    assert User.__table__.c.verified.nullable is False
    verified = db.session.execute(text(
        'INSERT INTO "user" (user_name) VALUES (:name) RETURNING verified'),
        {'name': 'rawinsert'}).scalar()
    assert verified is False


def test_user_unread_notifications_cannot_be_null(db_session):
    """`unread_notifications += 1` raises TypeError on a NULL, and many places do it."""
    user = make_user(make_instance('remote.example'), 'someone', local=True)
    user.unread_notifications = None

    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


def test_user_unread_notifications_defaults_to_zero_in_the_database(db_session):
    """Written with raw SQL, so only the server default can supply the value."""
    assert User.__table__.c.unread_notifications.nullable is False
    unread = db.session.execute(text(
        'INSERT INTO "user" (user_name) VALUES (:name) RETURNING unread_notifications'),
        {'name': 'rawinsert'}).scalar()
    assert unread == 0
