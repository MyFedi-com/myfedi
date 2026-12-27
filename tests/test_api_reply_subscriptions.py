"""Turning a comment's notifications on and off through the API's `put_reply_subscribe`, on the api_baseline rows."""
import pytest
from flask import g
from sqlalchemy import text

from app import db
from app.models import Post, PostReply, User


def test_api_reply_subscriptions(app, api_baseline):
    from app.api.alpha.utils.reply import put_reply_subscribe

    # A real request gets g.admin_ids from a before_request hook, and reply_view reads it.
    g.admin_ids = []

    user_id = api_baseline.user1.id
    user = db.session.get(User, user_id)
    assert user is not None and hasattr(user, 'id')
    jwt = user.encode_jwt_token()
    assert jwt is not None
    auth = f'Bearer {jwt}'

    existing_subs = db.session.execute(
        text('SELECT entity_id FROM "notification_subscription" WHERE user_id = :user_id AND type = 4'),
        {"user_id": user_id}).scalars()
    reply = PostReply.query.filter(PostReply.id.not_in(existing_subs), PostReply.deleted == False).first()
    assert reply is not None and hasattr(reply, 'id')

    data = {"comment_id": reply.id, "subscribe": True}
    result = put_reply_subscribe(auth, data)
    assert result is not None and result['comment_view']['activity_alert'] == True
    data = {"comment_id": reply.id, "subscribe": False}
    result = put_reply_subscribe(auth, data)
    assert result is not None and result['comment_view']['activity_alert'] == False

    data = {"comment_id": reply.id, "subscribe": False}
    with pytest.raises(Exception) as ex:
        put_reply_subscribe(auth, data)
    assert str(ex.value) == 'A subscription for this comment did not exist.'

    existing_subs = db.session.execute(
        text('SELECT entity_id FROM "notification_subscription" WHERE user_id = :user_id AND type = 4'),
        {"user_id": user_id}).scalars()
    reply = PostReply.query.filter(PostReply.id.in_(existing_subs), PostReply.deleted == False).first()
    if reply:
        data = {"comment_id": reply.id, "subscribe": True}
        with pytest.raises(Exception) as ex:
            put_reply_subscribe(auth, data)
        assert str(ex.value) == 'A subscription for this comment already existed.'

    reply = PostReply.query.filter(PostReply.deleted == True).first()
    if reply:
        data = {"comment_id": reply.id, "subscribe": True}
        with pytest.raises(Exception):
            result = put_reply_subscribe(auth, data)
    reply = PostReply.query.filter_by(deleted=True).join(Post, Post.id == PostReply.post_id).filter_by(
        deleted=True).first()
    if reply:
        data = {"comment_id": reply.id, "subscribe": True}
        with pytest.raises(Exception):
            result = put_reply_subscribe(auth, data)

    existing_subs = db.session.execute(
        text('SELECT entity_id FROM "notification_subscription" WHERE user_id = :user_id AND type = 4'),
        {"user_id": user_id}).scalars()
    reply = PostReply.query.filter(PostReply.id.in_(existing_subs), PostReply.deleted == True).first()
    if reply:
        data = {"comment_id": reply.id, "subscribe": False}
        with pytest.raises(Exception):
            result = put_reply_subscribe(auth, data)
    existing_subs = db.session.execute(
        text('SELECT entity_id FROM "notification_subscription" WHERE user_id = :user_id AND type = 4'),
        {"user_id": user_id}).scalars()
    reply = PostReply.query.filter(PostReply.id.in_(existing_subs), PostReply.deleted == True).join(Post,
                                                                                                    Post.id == PostReply.post_id).filter_by(
        deleted=True).first()
    if reply:
        data = {"comment_id": reply.id, "subscribe": False}
        with pytest.raises(Exception):
            result = put_reply_subscribe(auth, data)
