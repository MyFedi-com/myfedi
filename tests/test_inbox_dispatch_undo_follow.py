"""The inbox dispatcher's Undo of a Follow, which leaves a community or a feed, or stops following a local user.

A follow of a community or a feed has two rows, a membership and a join request, and either may be missing, so each is
tested alone. The Undo lowers a community's `subscriptions_count` only for a local follower, so a remote one leaving
does not change it. It lowers a feed's for everyone.
"""
from datetime import timedelta

from app import db
from app.models import (ActivityPubLog, CommunityJoinRequest, CommunityMember,
                        FeedJoinRequest, FeedMember, UserFollower, utcnow)
from app.activitypub import routes as activitypub_routes
from tests.factories import (inbox_activity, make_community, make_community_join_request,
                             make_community_member, make_feed, make_feed_join_request,
                             make_feed_member, make_follow, make_instance, make_user,
                             seed_community_owner)
from tests.test_inbox_dispatch_preamble import dispatch


def undo_follow_activity(actor, target_ap_id):
    """An Undo by `actor` of their Follow of `target_ap_id`."""
    return inbox_activity(actor, activity_type='Undo',
                          object={'type': 'Follow', 'object': target_ap_id})


def test_undo_follow_of_a_community_removes_membership_and_join_request(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    follower = make_user(instance, 'follower')
    community = make_community(host='peer.example')
    make_community_member(follower, community)
    make_community_join_request(follower, community)
    community.subscriptions_count = 5
    stale = utcnow() - timedelta(days=3)
    community.last_active = stale
    follower.last_seen = stale
    db.session.commit()
    community_id, follower_id = community.id, follower.id

    dispatch(undo_follow_activity(follower, community.ap_profile_id))

    db.session.expire_all()
    assert db.session.query(CommunityMember).filter_by(
        user_id=follower_id, community_id=community_id).first() is None
    assert db.session.query(CommunityJoinRequest).filter_by(
        user_id=follower_id, community_id=community_id).first() is None
    fresh = db.session.get(type(community), community_id)
    assert fresh.subscriptions_count == 5  # it counts local subscribers only, and this follower is remote
    assert fresh.last_active > stale
    assert db.session.get(type(follower), follower_id).last_seen > stale

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_undo_follow_of_a_community_with_no_membership_leaves_the_count_alone(app, db_session, monkeypatch):
    """`last_active` stays as it was, which shows that leaving was not counted as activity for someone who was not a
    member.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    follower = make_user(instance, 'follower')
    community = make_community(host='peer.example')
    make_community_join_request(follower, community)
    community.subscriptions_count = 5
    stale = utcnow() - timedelta(days=3)
    community.last_active = stale
    db.session.commit()
    community_id, follower_id = community.id, follower.id

    dispatch(undo_follow_activity(follower, community.ap_profile_id))

    db.session.expire_all()
    fresh = db.session.get(type(community), community_id)
    assert fresh.subscriptions_count == 5
    assert fresh.last_active == stale
    assert db.session.query(CommunityJoinRequest).filter_by(
        user_id=follower_id, community_id=community_id).first() is None

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_undo_follow_of_a_community_with_no_join_request_still_removes_membership(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    follower = make_user(instance, 'follower')
    community = make_community(host='peer.example')
    make_community_member(follower, community)
    community.subscriptions_count = 5
    db.session.commit()
    community_id, follower_id = community.id, follower.id

    dispatch(undo_follow_activity(follower, community.ap_profile_id))

    db.session.expire_all()
    assert db.session.query(CommunityMember).filter_by(
        user_id=follower_id, community_id=community_id).first() is None
    assert db.session.get(type(community), community_id).subscriptions_count == 5

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_undo_follow_of_a_feed_removes_membership_and_join_request(app, db_session, monkeypatch):
    """Unlike a community's, a feed's Undo does not touch the follower's `last_seen`."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    follower = make_user(instance, 'follower')
    feed = make_feed(instance, 'news')
    make_feed_member(follower, feed)
    make_feed_join_request(follower, feed)
    feed.subscriptions_count = 5
    stale = utcnow() - timedelta(days=3)
    follower.last_seen = stale
    db.session.commit()
    feed_id, follower_id = feed.id, follower.id

    dispatch(undo_follow_activity(follower, feed.ap_profile_id))

    db.session.expire_all()
    assert db.session.query(FeedMember).filter_by(user_id=follower_id, feed_id=feed_id).first() is None
    assert db.session.query(FeedJoinRequest).filter_by(user_id=follower_id, feed_id=feed_id).first() is None
    assert db.session.get(type(feed), feed_id).subscriptions_count == 4
    assert db.session.get(type(follower), follower_id).last_seen == stale

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_undo_follow_of_a_feed_with_no_membership_still_deletes_the_join_request(app, db_session, monkeypatch):
    """A join request alone is a follow that was never accepted, so there is no subscriber to count down."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    follower = make_user(instance, 'follower')
    feed = make_feed(instance, 'news')
    make_feed_join_request(follower, feed)
    feed.subscriptions_count = 5
    db.session.commit()
    feed_id, follower_id = feed.id, follower.id

    dispatch(undo_follow_activity(follower, feed.ap_profile_id))

    db.session.expire_all()
    assert db.session.query(FeedJoinRequest).filter_by(user_id=follower_id, feed_id=feed_id).first() is None
    assert db.session.get(type(feed), feed_id).subscriptions_count == 5
    assert ActivityPubLog.query.one().result == 'success'


def test_undo_follow_of_a_feed_with_no_join_request_still_removes_membership(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    follower = make_user(instance, 'follower')
    feed = make_feed(instance, 'news')
    make_feed_member(follower, feed)
    feed.subscriptions_count = 5
    db.session.commit()
    feed_id, follower_id = feed.id, follower.id

    dispatch(undo_follow_activity(follower, feed.ap_profile_id))

    db.session.expire_all()
    assert db.session.query(FeedMember).filter_by(user_id=follower_id, feed_id=feed_id).first() is None
    assert db.session.get(type(feed), feed_id).subscriptions_count == 4
    assert ActivityPubLog.query.one().result == 'success'


def test_undo_follow_of_a_local_user_deletes_an_accepted_follower(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    remote = make_user(instance, 'remote')
    local = make_user(None, 'local', local=True)
    local.ap_profile_id = f"{app.config['SERVER_URL']}/u/local".lower()
    db.session.commit()
    make_follow(local, remote, is_accepted=True, is_inward=True)
    local_id, remote_id = local.id, remote.id

    dispatch(undo_follow_activity(remote, local.ap_profile_id))

    db.session.expire_all()
    assert db.session.query(UserFollower).filter_by(
        local_user_id=local_id, remote_user_id=remote_id).first() is None

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_undo_follow_of_a_user_withdraws_a_pending_follow_request(app, db_session, monkeypatch):
    """A request that is not yet approved has `is_accepted` None, and must leave the local user's queue too."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    remote = make_user(instance, 'remote')
    local = make_user(None, 'local', local=True)
    local.ap_profile_id = f"{app.config['SERVER_URL']}/u/local".lower()
    db.session.commit()
    make_follow(local, remote, is_accepted=None, is_inward=True)
    local_id, remote_id = local.id, remote.id

    dispatch(undo_follow_activity(remote, local.ap_profile_id))

    db.session.expire_all()
    assert db.session.query(UserFollower).filter_by(
        local_user_id=local_id, remote_user_id=remote_id).first() is None
    assert ActivityPubLog.query.one().result == 'success'


def test_undo_follow_of_a_user_clears_a_rejected_follow_row(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    remote = make_user(instance, 'remote')
    local = make_user(None, 'local', local=True)
    local.ap_profile_id = f"{app.config['SERVER_URL']}/u/local".lower()
    db.session.commit()
    make_follow(local, remote, is_accepted=False, is_inward=True)
    local_id, remote_id = local.id, remote.id

    dispatch(undo_follow_activity(remote, local.ap_profile_id))

    db.session.expire_all()
    assert db.session.query(UserFollower).filter_by(
        local_user_id=local_id, remote_user_id=remote_id).first() is None


def test_undo_follow_from_a_remote_user_never_deletes_our_outward_follow_of_them(app, db_session, monkeypatch):
    """Our follow of them is stored under the same pair of users, with `is_inward` False."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    remote = make_user(instance, 'remote')
    local = make_user(None, 'local', local=True)
    local.ap_profile_id = f"{app.config['SERVER_URL']}/u/local".lower()
    db.session.commit()
    make_follow(local, remote, is_accepted=None, is_inward=False)
    local_id, remote_id = local.id, remote.id

    dispatch(undo_follow_activity(remote, local.ap_profile_id))

    db.session.expire_all()
    assert db.session.query(UserFollower).filter_by(
        local_user_id=local_id, remote_user_id=remote_id).first() is not None
    assert ActivityPubLog.query.count() == 0


def test_undo_follow_of_an_unresolvable_target_logs_failure(app, db_session, monkeypatch):
    """The lookup is doubled for this one URL only: the sender must still be found, and a real lookup of the target
    would fetch it.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    follower = make_user(instance, 'follower')
    target_ap_id = 'https://peer.example/c/gone'
    real_find_actor = activitypub_routes.find_actor_or_create_cached

    def fake_find_actor(actor, *args, **kwargs):
        if actor == target_ap_id:
            return None
        return real_find_actor(actor, *args, **kwargs)

    monkeypatch.setattr(activitypub_routes, 'find_actor_or_create_cached', fake_find_actor)

    dispatch(undo_follow_activity(follower, target_ap_id))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Unfound target'
