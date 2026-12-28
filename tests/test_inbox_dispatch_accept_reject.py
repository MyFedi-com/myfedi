"""What the inbox does with an Accept or a Reject of a follow that a member here sent to a community, a feed or a
person.

Two accounts are in play: the one that answers (the activity's actor, which is the community, feed or person followed)
and the member who asked. The member is named by the Follow object inside the activity, or by the bare id of that
Follow, as a.gup.pe sends it. Most tests assert the log row, as some outcomes differ in nothing else.
"""
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from app import db
from app.activitypub import routes as activitypub_routes
from app.activitypub.routes import ACCEPT_OF_NO_REQUEST
from app.constants import APLOG_REJECT
from app.models import ActivityPubLog, CommunityJoinRequest, CommunityMember, FeedJoinRequest, \
    FeedMember, UserFollower, UserFollowRequest, utcnow
from tests.factories import inbox_activity, make_community, make_community_join_request, \
    make_community_member, make_feed, make_feed_join_request, make_follow, make_instance, \
    make_user, make_user_follow_request
from tests.test_inbox_dispatch_preamble import dispatch


def _seed_agupe_community(host='peer.example'):
    """A remote community that answers follows. ap_fetched_at is set so that no refresh of the actor is fetched. An
    instance and a local user come first, as make_community points at id 1 of each.
    """
    instance = make_instance(host)
    make_user(None, 'community_owner', local=True)
    community = make_community(host=host)
    community.ap_fetched_at = utcnow()
    db.session.commit()
    return community, instance


def test_an_agupe_string_accept_admits_the_join_requests_user(app, db_session, monkeypatch):
    """a.gup.pe accepts by sending the follow request's id as a bare string. Its last path segment is the join request's
    uuid.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    joiner = make_user(instance, 'joiner')
    join_request = make_community_join_request(joiner, community)

    activity = inbox_activity(
        community, activity_type='Accept',
        object=f'https://peer.example/activities/follow/{join_request.uuid}')

    dispatch(activity)

    member = db.session.query(CommunityMember).filter_by(
        user_id=joiner.id, community_id=community.id).first()
    assert member is not None
    assert ActivityPubLog.query.one().result == 'success'


def test_an_accept_whose_actor_is_an_object_with_an_id_is_resolved_by_that_id(app, db_session, monkeypatch):
    """Discourse sends `actor` as `{'id': <uri>}` rather than the bare URI."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    joiner = make_user(instance, 'joiner')
    join_request = make_community_join_request(joiner, community)

    activity = inbox_activity(
        community, activity_type='Accept',
        object=f'https://peer.example/activities/follow/{join_request.uuid}')
    activity['actor'] = {'id': community.ap_profile_id}

    dispatch(activity)

    assert CommunityMember.query.filter_by(user_id=joiner.id, community_id=community.id).count() == 1
    assert ActivityPubLog.query.one().result == 'success'


def test_an_agupe_string_accept_for_an_unknown_request_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()

    dispatch(inbox_activity(
        community, activity_type='Accept',
        object='https://peer.example/activities/follow/00000000-0000-0000-0000-000000000000'))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Could not find recipient of Accept'
    assert CommunityMember.query.count() == 0


def test_an_accept_of_an_object_that_is_not_a_follow_is_refused(app, db_session, monkeypatch):
    """Only an Accept of a Follow can admit anyone. The object here is a Join."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    joiner = make_user(instance, 'joiner')
    make_community_join_request(joiner, community)

    dispatch(inbox_activity(
        community, activity_type='Accept',
        object={'type': 'Join', 'actor': joiner.ap_profile_id, 'object': community.ap_profile_id}))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Could not find recipient of Accept'
    assert CommunityMember.query.count() == 0


def test_an_agupe_numeric_style_accept_retries_by_primary_key(app, db_session, monkeypatch):
    """Older join requests were sent with their number as the id, not a uuid."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    joiner = make_user(instance, 'joiner')
    join_request = make_community_join_request(joiner, community)

    activity = inbox_activity(
        community, activity_type='Accept',
        object=f'https://peer.example/activities/follow/{join_request.id}')

    dispatch(activity)

    member = db.session.query(CommunityMember).filter_by(
        user_id=joiner.id, community_id=community.id).first()
    assert member is not None
    assert ActivityPubLog.query.one().result == 'success'


def _seed_remote_feed(host='peer.example', name='peerfeed'):
    """A remote feed that answers follows."""
    instance = make_instance(host)
    feed = make_feed(instance, name=name)
    return feed, instance


def _stamp_remote_user(instance, name):
    """A remote user with ap_fetched_at set, so that looking them up fetches nothing."""
    user = make_user(instance, name)
    user.ap_fetched_at = utcnow()
    db.session.commit()
    return user


def _follow_object(actor_ap_profile_id):
    return {'type': 'Follow', 'actor': actor_ap_profile_id}


def test_a_banned_follow_object_actor_is_refused(app, db_session, monkeypatch):
    """The lookup is replaced for this one account, as it normally leaves out a banned actor. Only an account that was
    cached before its ban gets as far as this check, and the test config caches nothing.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    follower_instance = make_instance('follower.example')
    banned_follower = _stamp_remote_user(follower_instance, 'banned_follower')
    banned_follower.banned = True
    db.session.commit()

    real_find_actor_or_create_cached = activitypub_routes.find_actor_or_create_cached

    def _stub_find_actor_or_create_cached(actor, *args, **kwargs):
        target = actor['id'] if isinstance(actor, dict) else actor
        if target == banned_follower.ap_profile_id:
            return banned_follower
        return real_find_actor_or_create_cached(actor, *args, **kwargs)

    monkeypatch.setattr(activitypub_routes, 'find_actor_or_create_cached',
                        _stub_find_actor_or_create_cached)

    activity = inbox_activity(community, activity_type='Accept',
                              object=_follow_object(banned_follower.ap_profile_id))

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == f'{banned_follower.ap_id} is banned'


def test_a_follow_object_with_an_unresolvable_actor_is_refused(app, db_session, monkeypatch):
    """The actor has no scheme and no '@', so it names no server and is refused without a fetch."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()

    activity = inbox_activity(community, activity_type='Accept',
                              object=_follow_object('not-a-resolvable-actor'))

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Could not find recipient of Accept'


def test_the_community_branch_increments_subscriptions_for_a_non_bot_joiner(
        app, db_session, monkeypatch):
    """Also: the membership keeps the join request's joined_via_feed. last_active starts in the past, as a new
    community's is already the current time.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    joiner = make_user(None, 'joiner', local=True)
    joiner.ap_profile_id = joiner.ap_public_url = 'https://test.piefed.local/u/joiner'
    make_community_join_request(joiner, community, joined_via_feed=True)
    stale_last_active = utcnow() - timedelta(days=1)
    community.last_active = stale_last_active
    db.session.commit()

    activity = inbox_activity(community, activity_type='Accept',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    member = db.session.query(CommunityMember).filter_by(
        user_id=joiner.id, community_id=community.id).first()
    assert member is not None
    assert member.joined_via_feed is True
    assert community.subscriptions_count == 1
    assert community.last_active > stale_last_active
    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.exception_message is None


def test_the_community_branch_does_not_increment_subscriptions_for_a_bot_joiner(
        app, db_session, monkeypatch):
    """The bot still becomes a member. Only the count leaves it out."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    follower_instance = make_instance('follower.example')
    joiner = _stamp_remote_user(follower_instance, 'bot_joiner')
    joiner.bot = True
    db.session.commit()
    make_community_join_request(joiner, community)

    activity = inbox_activity(community, activity_type='Accept',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    member = db.session.query(CommunityMember).filter_by(
        user_id=joiner.id, community_id=community.id).first()
    assert member is not None
    assert community.subscriptions_count == 0
    assert ActivityPubLog.query.one().result == 'success'


def test_the_community_branch_already_a_member_still_logs_success(
        app, db_session, monkeypatch):
    """The log row has no message, which tells this from the membership race below."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    follower_instance = make_instance('follower.example')
    joiner = _stamp_remote_user(follower_instance, 'joiner')
    make_community_join_request(joiner, community)
    make_community_member(joiner, community)

    activity = inbox_activity(community, activity_type='Accept',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    members = db.session.query(CommunityMember).filter_by(
        user_id=joiner.id, community_id=community.id).all()
    assert len(members) == 1
    assert community.subscriptions_count == 0
    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.exception_message is None


def test_a_membership_race_is_caught_as_an_integrity_error(app, db_session, monkeypatch):
    """Another request may insert the membership between the check and the insert. The dispatcher's session is made to
    raise on the first CommunityMember it is given. The class must be SQLAlchemy's IntegrityError, as that is what a
    real race raises, and not psycopg2's. The log message proves that the rollback ran, as both paths log success.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    follower_instance = make_instance('follower.example')
    joiner = _stamp_remote_user(follower_instance, 'joiner')
    make_community_join_request(joiner, community)

    real_get_task_session = activitypub_routes.get_task_session
    state = {'raised': False}

    def _get_task_session_that_fails_once():
        real_session = real_get_task_session()
        real_add = real_session.add

        def _add(instance_to_add, *args, **kwargs):
            if not state['raised'] and isinstance(instance_to_add, CommunityMember):
                state['raised'] = True
                raise IntegrityError(
                    'INSERT INTO community_member', {},
                    Exception('duplicate key value violates unique constraint'))
            return real_add(instance_to_add, *args, **kwargs)

        real_session.add = _add
        return real_session

    monkeypatch.setattr(activitypub_routes, 'get_task_session',
                        _get_task_session_that_fails_once)

    activity = inbox_activity(community, activity_type='Accept',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    assert state['raised'] is True
    db.session.expire_all()
    member = db.session.query(CommunityMember).filter_by(
        user_id=joiner.id, community_id=community.id).first()
    assert member is None
    assert community.subscriptions_count == 0
    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.exception_message == 'Membership already exists'


def test_the_feed_branch_creates_membership_and_increments_subscriptions(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    feed, instance = _seed_remote_feed()
    joiner = _stamp_remote_user(instance, 'joiner')
    make_feed_join_request(joiner, feed)

    activity = inbox_activity(feed, activity_type='Accept',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    member = db.session.query(FeedMember).filter_by(
        user_id=joiner.id, feed_id=feed.id).first()
    assert member is not None
    assert feed.subscriptions_count == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.exception_message is None


def test_the_feed_branch_already_a_member_still_logs_success(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    feed, instance = _seed_remote_feed()
    joiner = _stamp_remote_user(instance, 'joiner')
    make_feed_join_request(joiner, feed)
    existing_member = FeedMember(user_id=joiner.id, feed_id=feed.id)
    db.session.add(existing_member)
    db.session.commit()

    activity = inbox_activity(feed, activity_type='Accept',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    members = db.session.query(FeedMember).filter_by(
        user_id=joiner.id, feed_id=feed.id).all()
    assert len(members) == 1
    assert feed.subscriptions_count == 0
    assert ActivityPubLog.query.one().result == 'success'


def test_the_user_branch_creates_a_new_follower_row(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')
    joiner = _stamp_remote_user(instance, 'joiner')
    make_user_follow_request(joiner, target)

    activity = inbox_activity(target, activity_type='Accept',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    follow = db.session.query(UserFollower).filter_by(
        local_user_id=joiner.id, remote_user_id=target.id, is_inward=False).first()
    assert follow is not None
    assert follow.is_accepted is True
    assert joiner.num_following == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.exception_message is None


def test_the_user_branch_flips_an_existing_follow_to_accepted(app, db_session, monkeypatch):
    """The follow is counted in num_following only now that it is accepted."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')
    joiner = _stamp_remote_user(instance, 'joiner')
    make_user_follow_request(joiner, target)
    make_follow(joiner, target, is_accepted=False, is_inward=False)

    activity = inbox_activity(target, activity_type='Accept',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    follows = db.session.query(UserFollower).filter_by(
        local_user_id=joiner.id, remote_user_id=target.id, is_inward=False).all()
    assert len(follows) == 1
    assert follows[0].is_accepted is True
    assert joiner.num_following == 1
    assert ActivityPubLog.query.one().result == 'success'


def _logged_as_unmatched():
    """The Accept is in the log as ignored, so an admin looking for why a follow never took finds it."""
    assert [(row.activity_type, row.result, row.exception_message) for row in ActivityPubLog.query.all()] == [
        ('Accept', 'ignored', ACCEPT_OF_NO_REQUEST)]


def test_the_community_branch_logs_an_accept_with_no_join_request(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    follower_instance = make_instance('follower.example')
    joiner = _stamp_remote_user(follower_instance, 'joiner')

    activity = inbox_activity(community, activity_type='Accept',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    _logged_as_unmatched()


def test_the_feed_branch_logs_an_accept_with_no_join_request(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    feed, instance = _seed_remote_feed()
    joiner = _stamp_remote_user(instance, 'joiner')

    activity = inbox_activity(feed, activity_type='Accept',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    _logged_as_unmatched()


def test_the_user_branch_logs_an_accept_with_no_join_request(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')
    joiner = _stamp_remote_user(instance, 'joiner')

    activity = inbox_activity(target, activity_type='Accept',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    _logged_as_unmatched()


def test_a_reject_for_a_missing_follow_request_is_handled(app, db_session, monkeypatch):
    """The request may have been withdrawn, or rejected already."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')
    joiner = _stamp_remote_user(instance, 'joiner')

    activity = inbox_activity(target, activity_type='Reject',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'No follow request to reject'


def test_a_reject_with_an_unresolvable_actor_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')

    activity = inbox_activity(target, activity_type='Reject',
                              object=_follow_object('not-a-resolvable-actor'))

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Could not find recipient of Reject'


def test_the_reject_community_branch_deletes_a_join_request_with_no_membership(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    follower_instance = make_instance('follower.example')
    joiner = _stamp_remote_user(follower_instance, 'joiner')
    make_community_join_request(joiner, community)

    activity = inbox_activity(community, activity_type='Reject',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    assert db.session.query(CommunityJoinRequest).filter_by(
        user_id=joiner.id, community_id=community.id).first() is None
    assert ActivityPubLog.query.one().result == 'success'


def test_the_reject_community_branch_deletes_a_membership_with_no_join_request(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    follower_instance = make_instance('follower.example')
    joiner = _stamp_remote_user(follower_instance, 'joiner')
    make_community_member(joiner, community)

    activity = inbox_activity(community, activity_type='Reject',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    assert db.session.query(CommunityMember).filter_by(
        user_id=joiner.id, community_id=community.id).first() is None
    assert ActivityPubLog.query.one().result == 'success'


def test_the_reject_feed_branch_deletes_a_join_request_with_no_membership(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    feed, instance = _seed_remote_feed()
    joiner = _stamp_remote_user(instance, 'joiner')
    make_feed_join_request(joiner, feed)

    activity = inbox_activity(feed, activity_type='Reject',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    assert db.session.query(FeedJoinRequest).filter_by(
        user_id=joiner.id, feed_id=feed.id).first() is None
    assert ActivityPubLog.query.one().result == 'success'


def test_the_reject_feed_branch_deletes_a_membership_with_no_join_request(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    feed, instance = _seed_remote_feed()
    joiner = _stamp_remote_user(instance, 'joiner')
    existing_member = FeedMember(user_id=joiner.id, feed_id=feed.id)
    db.session.add(existing_member)
    db.session.commit()

    activity = inbox_activity(feed, activity_type='Reject',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    assert db.session.query(FeedMember).filter_by(
        user_id=joiner.id, feed_id=feed.id).first() is None
    assert ActivityPubLog.query.one().result == 'success'


def test_the_reject_user_branch_flips_an_existing_follow_and_decrements(
        app, db_session, monkeypatch):
    """The follow request is deleted too, so a repeated Reject finds nothing to act on."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')
    joiner = _stamp_remote_user(instance, 'joiner')
    make_user_follow_request(joiner, target)
    make_follow(joiner, target, is_accepted=True, is_inward=False)

    activity = inbox_activity(target, activity_type='Reject',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    follow = db.session.query(UserFollower).filter_by(
        local_user_id=joiner.id, remote_user_id=target.id).first()
    assert follow.is_accepted is False
    assert joiner.num_following == 0
    assert ActivityPubLog.query.one().result == 'success'
    assert db.session.query(UserFollowRequest).filter_by(
        user_id=joiner.id, follow_id=target.id).first() is None


def test_a_reject_leaves_the_inward_follow_between_the_same_users_alone(app, db_session, monkeypatch):
    """The inward row has the same local_user_id and remote_user_id as the follow that the Reject is about."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')
    joiner = _stamp_remote_user(instance, 'joiner')
    make_user_follow_request(joiner, target)
    make_follow(joiner, target, is_accepted=True, is_inward=True)

    activity = inbox_activity(target, activity_type='Reject',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    inward = db.session.query(UserFollower).filter_by(
        local_user_id=joiner.id, remote_user_id=target.id, is_inward=True).one()
    assert inward.is_accepted is True


def test_a_reject_with_no_follower_row_leaves_num_following_alone(app, db_session, monkeypatch):
    """Only an accepted follow was counted, so there is nothing to take off."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')
    joiner = _stamp_remote_user(instance, 'joiner')
    make_user_follow_request(joiner, target)

    activity = inbox_activity(target, activity_type='Reject',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    assert db.session.query(UserFollower).filter_by(
        local_user_id=joiner.id, remote_user_id=target.id).first() is None
    assert joiner.num_following == 0
    assert ActivityPubLog.query.one().result == 'success'


def test_a_reject_of_a_pending_follow_leaves_num_following_alone(app, db_session, monkeypatch):
    """A follow that was never accepted was never counted."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')
    joiner = _stamp_remote_user(instance, 'joiner')
    make_user_follow_request(joiner, target)
    make_follow(joiner, target, is_accepted=False, is_inward=False)

    activity = inbox_activity(target, activity_type='Reject',
                              object=_follow_object(joiner.ap_profile_id))

    dispatch(activity)

    db.session.expire_all()
    assert joiner.num_following == 0


def test_a_reject_of_a_non_follow_object_is_logged_as_ignored(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')
    joiner = _stamp_remote_user(instance, 'joiner')

    activity = inbox_activity(target, activity_type='Reject',
                              object={'type': 'Undo', 'actor': joiner.ap_profile_id})

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Reject of an object that is not a Follow'


@pytest.mark.parametrize('activity_type', ['Accept', 'Reject'])
@pytest.mark.parametrize('malformed_object', [{'actor': 'https://follower.example/u/joiner'}, 42],
                         ids=['dict-without-type', 'int'])
def test_an_accept_or_reject_of_an_untyped_object_is_refused(
        app, db_session, monkeypatch, activity_type, malformed_object):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()

    activity = inbox_activity(community, activity_type=activity_type, object=malformed_object)

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == f'{activity_type} object is not an activity with a type'


def test_an_agupe_string_reject_cancels_the_join_request(app, db_session, monkeypatch):
    """A Reject that names the Follow by its id has the same effect as one that embeds it."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    joiner = make_user(instance, 'joiner')
    join_request = make_community_join_request(joiner, community)
    make_community_member(joiner, community)

    activity = inbox_activity(
        community, activity_type='Reject',
        object=f'https://peer.example/activities/follow/{join_request.uuid}')

    dispatch(activity)

    db.session.expire_all()
    assert ActivityPubLog.query.one().result == 'success'
    assert CommunityJoinRequest.query.count() == 0
    assert CommunityMember.query.filter_by(user_id=joiner.id, community_id=community.id).count() == 0


def test_an_agupe_numeric_style_reject_retries_by_primary_key(app, db_session, monkeypatch):
    """Older join requests were sent with their number as the id, not a uuid."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    joiner = make_user(instance, 'joiner')
    join_request = make_community_join_request(joiner, community)
    make_community_member(joiner, community)

    activity = inbox_activity(
        community, activity_type='Reject',
        object=f'https://peer.example/activities/follow/{join_request.id}')

    dispatch(activity)

    db.session.expire_all()
    assert ActivityPubLog.query.one().result == 'success'
    assert CommunityJoinRequest.query.count() == 0
    assert CommunityMember.query.filter_by(user_id=joiner.id, community_id=community.id).count() == 0


def test_an_agupe_string_reject_for_an_unknown_request_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()

    activity = inbox_activity(
        community, activity_type='Reject',
        object='https://peer.example/activities/follow/00000000-0000-0000-0000-000000000000')

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Could not find recipient of Reject'


def test_a_reject_is_logged_as_a_reject(app, db_session, monkeypatch):
    """Both on a success and on a refusal."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community, instance = _seed_agupe_community()
    follower_instance = make_instance('follower.example')
    joiner = _stamp_remote_user(follower_instance, 'joiner')
    make_community_join_request(joiner, community)

    dispatch(inbox_activity(community, activity_type='Reject',
                            object=_follow_object(joiner.ap_profile_id)))
    dispatch(inbox_activity(community, activity_type='Reject',
                            object=_follow_object('not-a-resolvable-actor')))

    logs = ActivityPubLog.query.order_by(ActivityPubLog.id).all()
    assert [log.result for log in logs] == ['success', 'failure']
    assert all(log.activity_type == APLOG_REJECT[1] for log in logs)


def _user_follow_id(request):
    """The id of a member's Follow of a person, which ends in the UserFollowRequest's uuid. ActivityStreams lets an
    answer's object be that id.
    """
    return f'https://test.piefed.local/activities/follow_user/{request.uuid}'


def test_an_accept_naming_a_user_follow_by_its_id_accepts_it(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')
    joiner = _stamp_remote_user(instance, 'joiner')
    request = make_user_follow_request(joiner, target)

    dispatch(inbox_activity(target, activity_type='Accept', object=_user_follow_id(request)))

    db.session.expire_all()
    follow = db.session.query(UserFollower).filter_by(local_user_id=joiner.id, remote_user_id=target.id,
                                                      is_inward=False).first()
    assert follow is not None and follow.is_accepted is True
    assert ActivityPubLog.query.one().result == 'success'


def test_a_reject_naming_a_user_follow_by_its_id_rejects_it(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')
    joiner = _stamp_remote_user(instance, 'joiner')
    request = make_user_follow_request(joiner, target)
    make_follow(joiner, target, is_accepted=True, is_inward=False)

    dispatch(inbox_activity(target, activity_type='Reject', object=_user_follow_id(request)))

    db.session.expire_all()
    assert db.session.query(UserFollower).filter_by(local_user_id=joiner.id, remote_user_id=target.id).one() \
        .is_accepted is False
    assert db.session.query(UserFollowRequest).filter_by(user_id=joiner.id).first() is None


@pytest.mark.parametrize('activity_type', ['Accept', 'Reject'])
def test_only_the_followed_account_can_answer_a_user_follow_by_its_id(app, db_session, monkeypatch, activity_type):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    target = _stamp_remote_user(instance, 'target')
    joiner = _stamp_remote_user(instance, 'joiner')
    mallory = _stamp_remote_user(instance, 'mallory')
    request = make_user_follow_request(joiner, target)

    dispatch(inbox_activity(mallory, activity_type=activity_type, object=_user_follow_id(request)))

    db.session.expire_all()
    assert db.session.query(UserFollower).filter_by(local_user_id=joiner.id).first() is None
    assert db.session.query(UserFollowRequest).filter_by(user_id=joiner.id).count() == 1
    assert ActivityPubLog.query.one().result == 'ignored'


@pytest.mark.parametrize('activity_type', ['Accept', 'Reject'])
@pytest.mark.parametrize('object_uri', ['https://test.piefed.local/activities/follow_user/not-a-uuid',
                                        'https://test.piefed.local/activities/follow_user/'
                                        '00000000-0000-4000-8000-000000000000',
                                        'https://peer.example/activities/follow/2147483648',
                                        'https://peer.example/activities/follow/999'],
                         ids=['not-a-uuid', 'unknown-uuid', 'past-an-integer-key', 'unknown-number'])
def test_an_answer_naming_no_follow_request_this_instance_holds_is_refused(app, db_session, monkeypatch,
                                                                          activity_type, object_uri):
    """A last segment that is neither a uuid nor a number that fits the key would make Postgres raise."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    target = _stamp_remote_user(make_instance('peer.example'), 'target')

    dispatch(inbox_activity(target, activity_type=activity_type, object=object_uri))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == f'Could not find recipient of {activity_type}'
