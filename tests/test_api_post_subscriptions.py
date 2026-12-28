"""Turning a post's notifications on and off through the API's `put_post_subscribe`, on the api_baseline rows."""
import pytest
from flask import g
from sqlalchemy import text
from sqlalchemy.exc import NoResultFound

from app import db
from app.constants import NOTIF_POST, POST_STATUS_REVIEWING
from app.models import NotificationSubscription, Post, User


def test_api_post_subscriptions(app, api_baseline):
    from app.api.alpha.utils.post import put_post_subscribe

    # A real request gets g.admin_ids from a before_request hook, and post_view reads it.
    g.admin_ids = []

    user_id = api_baseline.user1.id
    user = db.session.get(User, user_id)
    assert user is not None and hasattr(user, 'id')
    jwt = user.encode_jwt_token()
    assert jwt is not None
    auth = f'Bearer {jwt}'

    existing_subs = db.session.execute(
        text('SELECT entity_id FROM "notification_subscription" WHERE user_id = :user_id AND type = 3'),
        {"user_id": user_id}).scalars()
    post = Post.query.filter(Post.id.not_in(existing_subs), Post.deleted == False,
                             Post.status > POST_STATUS_REVIEWING).first()
    assert post is not None and hasattr(post, 'id')

    data = {"post_id": post.id, "subscribe": True}
    result = put_post_subscribe(auth, data)
    assert result is not None and result['post_view']['activity_alert'] == True
    data = {"post_id": post.id, "subscribe": False}
    result = put_post_subscribe(auth, data)
    assert result is not None and result['post_view']['activity_alert'] == False

    data = {"post_id": post.id, "subscribe": False}
    with pytest.raises(Exception) as ex:
        put_post_subscribe(auth, data)
    assert str(ex.value) == 'A subscription for this post did not exist.'

    existing_subs = db.session.execute(
        text('SELECT entity_id FROM "notification_subscription" WHERE user_id = :user_id AND type = 3'),
        {"user_id": user_id}).scalars()
    post = Post.query.filter(Post.id.in_(existing_subs), Post.deleted == False,
                             Post.status > POST_STATUS_REVIEWING).first()
    assert post is not None and hasattr(post, 'id')
    data = {"post_id": post.id, "subscribe": True}
    with pytest.raises(Exception) as ex:
        put_post_subscribe(auth, data)
    assert str(ex.value) == 'A subscription for this post already existed.'


@pytest.mark.parametrize('subscribe', [True, False])
def test_a_deleted_posts_subscription_cannot_be_changed(app, api_baseline, subscribe):
    """Neither made, on post1, nor ended, on post2, which user1 subscribes to."""
    from app.api.alpha.utils.post import put_post_subscribe

    g.admin_ids = []
    auth = f'Bearer {api_baseline.user1.encode_jwt_token()}'
    post = api_baseline.post1 if subscribe else api_baseline.post2
    post.deleted = True
    db.session.commit()

    with pytest.raises(NoResultFound):
        put_post_subscribe(auth, {'post_id': post.id, 'subscribe': subscribe})

    held = NotificationSubscription.query.filter_by(user_id=api_baseline.user1.id, entity_id=post.id, type=NOTIF_POST)
    assert held.count() == (0 if subscribe else 1)
