"""put_community_subscribe: subscribing, unsubscribing and the refusals.

Every query here that takes a `.first()` has an ORDER BY. Without one PostgreSQL may return the matching rows in either
order, depending on the join it picks from its statistics.
"""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import NoResultFound

from app import db
from app.constants import NOTIF_COMMUNITY
from app.models import Community, CommunityBan, NotificationSubscription, User


def _subscribable_community(user_id):
    """The community with the lowest id that `user_id` could subscribe to, or None: not subscribed already, not
    banned, and not one that has banned the user.
    """
    existing_subs = db.session.execute(
        text('SELECT entity_id FROM "notification_subscription" WHERE user_id = :user_id AND type = 1'),
        {"user_id": user_id}).scalars().all()
    existing_bans = db.session.execute(
        text('SELECT community_id FROM "community_ban" WHERE user_id = :user_id'),
        {"user_id": user_id}).scalars().all()
    return Community.query.filter(Community.id.not_in(existing_subs),
                                  Community.id.not_in(existing_bans),
                                  Community.banned == False).order_by(Community.id).first()


def test_api_community_subscriptions(app, api_baseline):
    from app.api.alpha.utils.community import put_community_subscribe

    user_id = api_baseline.user1.id
    user = db.session.get(User, user_id)
    assert user is not None and hasattr(user, 'id')
    jwt = user.encode_jwt_token()
    assert jwt is not None
    auth = f'Bearer {jwt}'

    community = _subscribable_community(user_id)
    assert community is not None and hasattr(community, 'id')

    data = {"community_id": community.id, "subscribe": True}
    result = put_community_subscribe(auth, data)
    assert result is not None and result['community_view']['activity_alert'] == True
    data = {"community_id": community.id, "subscribe": False}
    result = put_community_subscribe(auth, data)
    assert result is not None and result['community_view']['activity_alert'] == False

    data = {"community_id": community.id, "subscribe": False}
    with pytest.raises(Exception) as ex:
        put_community_subscribe(auth, data)
    assert str(ex.value) == 'A subscription for this community did not exist.'

    existing_subs = db.session.execute(
        text('SELECT entity_id FROM "notification_subscription" WHERE user_id = :user_id AND type = 1'),
        {"user_id": user_id}).scalars().all()
    community = Community.query.filter(Community.id.in_(existing_subs),
                                       Community.banned == False).order_by(Community.id).first()
    assert community is not None and hasattr(community, 'id')
    data = {"community_id": community.id, "subscribe": True}
    with pytest.raises(Exception) as ex:
        put_community_subscribe(auth, data)
    assert str(ex.value) == 'A subscription for this community already existed.'

    existing_bans = db.session.execute(text('SELECT community_id FROM "community_ban" WHERE user_id = :user_id'),
                                       {"user_id": user_id}).scalars().all()
    existing_subs = db.session.execute(
        text('SELECT entity_id FROM "notification_subscription" WHERE user_id = :user_id AND type = 1'),
        {"user_id": user_id}).scalars().all()
    community = Community.query.filter(Community.id.in_(existing_bans), Community.id.not_in(existing_subs),
                                       Community.banned == False).order_by(Community.id).first()
    assert community is not None and hasattr(community, 'id')
    data = {"community_id": community.id, "subscribe": True}
    with pytest.raises(Exception) as ex:
        result = put_community_subscribe(auth, data)
    assert str(ex.value) == 'You are banned from this community.'


def test_the_subscribable_community_is_the_same_under_either_join_plan(app, api_baseline):
    """Switching `enable_nestloop` makes PostgreSQL use one join and then the other, which return the rows in
    different orders. The second community is needed, as a single match has no order. `SET LOCAL` ends with the
    transaction, so nothing leaks out.
    """
    from tests.factories import make_community

    second_candidate = make_community('community5')
    assert second_candidate.id > api_baseline.community1.id

    chosen = []
    for nestloop in ('on', 'off'):
        db.session.execute(text(f'SET LOCAL enable_nestloop = {nestloop}'))
        community = _subscribable_community(api_baseline.user1.id)
        assert community is not None
        chosen.append(community.id)

    assert chosen == [api_baseline.community1.id, api_baseline.community1.id]


def test_the_candidate_query_skips_a_community_the_user_is_banned_from(app, api_baseline):
    """`api_baseline` bans user1 from community3, so without this the subscribe test could pick a community that
    refuses it.
    """
    user_id = api_baseline.user1.id
    assert _subscribable_community(user_id).id == api_baseline.community1.id

    db.session.add(CommunityBan(user_id=user_id, community_id=api_baseline.community1.id, banned_by=user_id))
    db.session.commit()

    remaining = _subscribable_community(user_id)
    assert remaining is None, (
        'api_baseline leaves community2 (already subscribed), community3 (banned from) and '
        'bannedcommunity (banned) as the only other rows, so banning user1 from community1 '
        f'must exhaust the candidates -- got community id {remaining.id if remaining else None}'
    )


@pytest.mark.parametrize('subscribe', [True, False])
def test_a_banned_communitys_subscription_cannot_be_changed(app, api_baseline, subscribe):
    """Neither made, nor ended, on community2, whose notifications user1 gets."""
    from app.api.alpha.utils.community import put_community_subscribe

    auth = f'Bearer {api_baseline.user1.encode_jwt_token()}'
    community = api_baseline.banned_community if subscribe else api_baseline.community2
    community.banned = True
    db.session.commit()

    with pytest.raises(NoResultFound):
        put_community_subscribe(auth, {'community_id': community.id, 'subscribe': subscribe})

    held = NotificationSubscription.query.filter_by(user_id=api_baseline.user1.id, entity_id=community.id,
                                                    type=NOTIF_COMMUNITY)
    assert held.count() == (0 if subscribe else 1)
