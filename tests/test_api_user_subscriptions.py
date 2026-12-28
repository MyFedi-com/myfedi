"""Subscribing to a person's posts: `put_user_subscribe` in the API, and `subscribe_user` from the web."""
import pytest
from sqlalchemy import text

from app import db
from app.constants import NOTIF_USER, SRC_WEB
from app.models import NotificationSubscription, User


def test_api_user_subscriptions(app, api_baseline):
    from app.api.alpha.utils.user import put_user_subscribe

    user_id = api_baseline.user1.id
    user = db.session.get(User, user_id)
    assert user is not None and hasattr(user, 'id')
    jwt = user.encode_jwt_token()
    assert jwt is not None
    auth = f'Bearer {jwt}'

    # add and remove
    existing_subs = db.session.execute(
        text('SELECT entity_id FROM "notification_subscription" WHERE user_id = :user_id AND type = 0'),
        {"user_id": user_id}).scalars()
    # The query has no order, so it must leave out anyone who has blocked this user, and (below) the user: subscribing
    # to either is refused.
    existing_bans = db.session.execute(text('SELECT blocker_id FROM "user_block" WHERE blocked_id = :user_id'),
                                       {"user_id": user_id}).scalars()
    person = User.query.filter(User.id.not_in(existing_subs), User.id.not_in(existing_bans),
                               User.id != user_id, User.banned == False).first()
    assert person is not None and hasattr(person, 'id')

    data = {"person_id": person.id, "subscribe": True}
    result = put_user_subscribe(auth, data)
    assert result is not None and result['person_view']['activity_alert'] == True
    data = {"person_id": person.id, "subscribe": False}
    result = put_user_subscribe(auth, data)
    assert result is not None and result['person_view']['activity_alert'] == False

    data = {"person_id": person.id, "subscribe": False}
    with pytest.raises(Exception) as ex:
        put_user_subscribe(auth, data)
    assert str(ex.value) == 'A subscription for this user did not exist.'

    existing_subs = db.session.execute(
        text('SELECT entity_id FROM "notification_subscription" WHERE user_id = :user_id AND type = 0'),
        {"user_id": user_id}).scalars()
    person = User.query.filter(User.id.in_(existing_subs), User.banned == False).first()
    assert person is not None and hasattr(user, 'id')
    data = {"person_id": person.id, "subscribe": True}
    with pytest.raises(Exception) as ex:
        put_user_subscribe(auth, data)
    assert str(ex.value) == 'A subscription for this user already existed.'

    data = {"person_id": user_id, "subscribe": True}
    with pytest.raises(Exception) as ex:
        put_user_subscribe(auth, data)
    assert str(ex.value) == 'Target must be a another user.'

    existing_bans = db.session.execute(text('SELECT blocker_id FROM "user_block" WHERE blocked_id = :user_id'),
                                       {"user_id": user_id}).scalars()
    existing_subs = db.session.execute(
        text('SELECT entity_id FROM "notification_subscription" WHERE user_id = :user_id AND type = 0'),
        {"user_id": user_id}).scalars()
    person = User.query.filter(User.id.in_(existing_bans), User.id.not_in(existing_subs),
                               User.banned == False).first()
    assert person is not None
    data = {"person_id": person.id, "subscribe": True}
    with pytest.raises(Exception) as ex:
        result = put_user_subscribe(auth, data)
    assert str(ex.value) == 'This user has blocked you.'


def test_web_user_subscribe_self_does_not_create_subscription(app, api_baseline):
    """From the web `subscribe_user` flashes a message instead of raising, so it must also stop before it creates the
    row.
    """
    from flask_login import login_user

    from app.shared.user import subscribe_user

    user1 = api_baseline.user1

    with app.test_request_context():
        login_user(user1)
        subscribe_user(user1.id, True, SRC_WEB)

    created = NotificationSubscription.query.filter_by(entity_id=user1.id, user_id=user1.id,
                                                        type=NOTIF_USER).first()
    assert created is None


def test_web_user_subscribe_blocked_does_not_create_subscription(app, api_baseline):
    """A block must hold for the web as it does for the API."""
    from flask_login import login_user

    from app.shared.user import subscribe_user

    user1 = api_baseline.user1
    user4 = api_baseline.user4  # blocks user1

    with app.test_request_context():
        login_user(user1)
        subscribe_user(user4.id, True, SRC_WEB)

    created = NotificationSubscription.query.filter_by(entity_id=user4.id, user_id=user1.id,
                                                        type=NOTIF_USER).first()
    assert created is None


@pytest.mark.parametrize('subscribe', [True, False])
def test_a_banned_persons_subscription_cannot_be_changed(app, api_baseline, subscribe):
    """Neither made nor ended: to the subscriber a banned account is one nobody holds."""
    from werkzeug.exceptions import NotFound

    from app.api.alpha.utils.user import put_user_subscribe

    auth = f'Bearer {api_baseline.user1.encode_jwt_token()}'
    person = api_baseline.user3 if subscribe else api_baseline.user2
    person.banned = True
    db.session.commit()

    with pytest.raises(NotFound):
        put_user_subscribe(auth, {'person_id': person.id, 'subscribe': subscribe})

    held = NotificationSubscription.query.filter_by(user_id=api_baseline.user1.id, entity_id=person.id, type=NOTIF_USER)
    assert held.count() == (0 if subscribe else 1)
