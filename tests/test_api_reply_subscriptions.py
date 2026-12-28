"""Turning a comment's notifications on and off through the API's `put_reply_subscribe`, on the api_baseline rows."""
import pytest
from flask import g
from sqlalchemy import text
from sqlalchemy.exc import NoResultFound

from app import db
from app.constants import NOTIF_REPLY
from app.models import NotificationSubscription, PostReply, User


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


def test_subscribing_twice_is_refused(app, api_baseline):
    from app.api.alpha.utils.reply import put_reply_subscribe

    g.admin_ids = []
    auth = f'Bearer {api_baseline.user1.encode_jwt_token()}'
    data = {'comment_id': api_baseline.reply1.id, 'subscribe': True}
    put_reply_subscribe(auth, data)

    with pytest.raises(Exception) as ex:
        put_reply_subscribe(auth, data)

    assert str(ex.value) == 'A subscription for this comment already existed.'


@pytest.mark.parametrize('deleted', ['reply1', 'post1'])
@pytest.mark.parametrize('subscribe', [True, False])
def test_a_deleted_comments_subscription_cannot_be_changed(app, api_baseline, subscribe, deleted):
    """Neither made nor ended, whether the comment is deleted or the post it is on."""
    from app.api.alpha.utils.reply import put_reply_subscribe

    g.admin_ids = []
    auth = f'Bearer {api_baseline.user1.encode_jwt_token()}'
    reply = api_baseline.reply1
    if not subscribe:
        put_reply_subscribe(auth, {'comment_id': reply.id, 'subscribe': True})
    getattr(api_baseline, deleted).deleted = True
    db.session.commit()

    with pytest.raises(NoResultFound):
        put_reply_subscribe(auth, {'comment_id': reply.id, 'subscribe': subscribe})

    held = NotificationSubscription.query.filter_by(user_id=api_baseline.user1.id, entity_id=reply.id,
                                                    type=NOTIF_REPLY)
    assert held.count() == (0 if subscribe else 1)
