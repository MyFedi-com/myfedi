"""The inbox dispatcher's Follow arm, where the target is a community, a feed or a person. Covers who is refused, who is
told so with a Reject, what is stored, and the Accept.

A refused Follow of one of our communities is answered with a Reject. A refused Follow of a feed or a person is
only logged. The answer's type and the id of the Follow it echoes are checked, and in most tests its actor and key too,
because the peer matches on those.
"""

import pytest
from cachelib import SimpleCache
from flask import current_app

from app import cache, db
from app.activitypub import routes as activitypub_routes
from app.activitypub.signature import RsaKeys
from app.constants import INVITE_MEMBERS_ONLY, NOTIF_FOLLOW, NOTIF_FOLLOW_REQUEST
from app.models import ActivityPubLog, AllowedInstances, BannedInstances, CommunityInvitation, CommunityMember, \
    FeedMember, Notification, UserFollower, utcnow
from app.utils import can_create_post_reply, get_setting, instance_banned, set_setting
from tests.factories import ban_user_from_community, inbox_activity, make_community, \
    make_community_member, make_feed, make_follow, make_instance, make_instance_block, \
    make_site, make_user, make_user_block
from tests.test_inbox_dispatch_preamble import dispatch


def record_sends(monkeypatch):
    """Double `send_post_request` in routes and return the list of (uri, body, key_id) it records. It is patched there
    because routes imports it by name.
    """
    sends = []
    monkeypatch.setattr(
        activitypub_routes, 'send_post_request',
        lambda uri, body, private_key, key_id, **kw: sends.append((uri, body, key_id)))
    return sends


def _seed_follow_of_local_community(name='microblogs', local_only=False):
    """A remote follower and a local community with keys to sign its answer. The community's owner is created first,
    because `make_community` gives it owner and instance id 1.
    """
    make_site()
    owner_instance = make_instance('owner.example')
    make_user(owner_instance, 'community_owner')
    community = make_community(name)
    community.local_only = local_only
    private_key, public_key = RsaKeys.generate_keypair()
    community.private_key = private_key
    community.public_key = public_key

    peer_instance = make_instance('peer.example')
    follower = make_user(peer_instance, 'alice')
    follower.ap_fetched_at = utcnow()

    db.session.commit()
    return follower, community


def test_a_follow_of_an_unresolvable_target_is_refused(app, db_session, monkeypatch):
    """The target has no host, so it is refused before any lookup. A real URL that is not known here would be fetched.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    instance = make_instance('peer.example')
    follower = make_user(instance, 'alice')
    follower.ap_fetched_at = utcnow()
    db.session.commit()

    activity = inbox_activity(follower, activity_type='Follow', object_uri='not-a-real-target')

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == 'Could not find target of Follow'


def test_a_follow_of_a_local_only_community_is_rejected(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    follower, community = _seed_follow_of_local_community(local_only=True)

    activity = inbox_activity(follower, activity_type='Follow', object_uri=community.ap_profile_id)
    follow_id = activity['id']

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == \
        'Local only cannot be followed by remote users'

    assert len(sends) == 1
    uri, body, key_id = sends[0]
    assert uri == follower.ap_inbox_url
    assert body['type'] == 'Reject'
    assert body['object']['id'] == follow_id
    assert body['actor'] == community.public_url()
    assert key_id == f'{community.public_url()}#main-key'


def test_a_follow_from_a_banned_user_is_rejected(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    follower, community = _seed_follow_of_local_community(local_only=False)
    ban_user_from_community(follower, community)

    activity = inbox_activity(follower, activity_type='Follow', object_uri=community.ap_profile_id)
    follow_id = activity['id']

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == 'Remote user has been banned'

    assert len(sends) == 1
    uri, body, key_id = sends[0]
    assert uri == follower.ap_inbox_url
    assert body['type'] == 'Reject'
    assert body['object']['id'] == follow_id
    assert body['actor'] == community.public_url()
    assert key_id == f'{community.public_url()}#main-key'


def test_a_follow_of_a_local_community_creates_membership_and_accepts(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    follower, community = _seed_follow_of_local_community()

    before = utcnow()
    activity = inbox_activity(follower, activity_type='Follow', object_uri=community.ap_profile_id)
    follow_id = activity['id']

    dispatch(activity)

    db.session.expire_all()

    member = CommunityMember.query.filter_by(user_id=follower.id, community_id=community.id).first()
    assert member is not None

    refreshed_community = db.session.get(type(community), community.id)
    refreshed_follower = db.session.get(type(follower), follower.id)
    # a remote follower: counted among everyone, not among the people here, as the Undo has it
    assert (refreshed_community.subscriptions_count, refreshed_community.total_subscriptions_count) == (0, 1)
    assert refreshed_community.last_active >= before
    assert refreshed_follower.last_seen >= before

    assert len(sends) == 1
    uri, body, key_id = sends[0]
    assert uri == follower.ap_inbox_url
    assert body['type'] == 'Accept'
    assert body['object']['id'] == follow_id
    assert body['actor'] == community.public_url()
    assert key_id == f'{community.public_url()}#main-key'

    log = ActivityPubLog.query.one()
    assert log.activity_type == 'Follow'
    assert log.result == 'success'


@pytest.mark.parametrize('invited', [False, True])
def test_a_follow_of_a_community_that_takes_an_invitation(app, db_session, monkeypatch, invited):
    """A private community is normally local-only too, which refuses every Follow; this one is not."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    follower, community = _seed_follow_of_local_community()
    community.private = True
    community.invitations = INVITE_MEMBERS_ONLY
    if invited:
        db.session.add(CommunityInvitation(community_id=community.id, user_id=follower.id))
    db.session.commit()

    dispatch(inbox_activity(follower, activity_type='Follow', object_uri=community.ap_profile_id))

    assert [body['type'] for _uri, body, _key in sends] == ['Accept' if invited else 'Reject']
    assert CommunityMember.query.count() == invited
    if not invited:
        assert ActivityPubLog.query.one().exception_message == 'Joining takes an invitation'


def test_a_new_member_of_a_private_community_may_comment_at_once(app, db_session, monkeypatch):
    """The list of someone's private communities is cached, and was read before they joined."""
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    record_sends(monkeypatch)
    follower, community = _seed_follow_of_local_community()
    community.private = True
    follower.ap_domain = 'peer.example'
    db.session.commit()
    assert can_create_post_reply(follower, community) is False

    dispatch(inbox_activity(follower, activity_type='Follow', object_uri=community.ap_profile_id))

    db.session.expire_all()
    assert can_create_post_reply(follower, community) is True


def test_a_follow_from_an_existing_member_re_sends_the_accept(
        app, db_session, monkeypatch):
    """A peer that lost our Accept sends the Follow again, so it must be answered again. Nothing is counted twice."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    follower, community = _seed_follow_of_local_community()
    make_community_member(follower, community)

    activity = inbox_activity(follower, activity_type='Follow', object_uri=community.ap_profile_id)

    dispatch(activity)

    db.session.expire_all()
    refreshed_community = db.session.get(type(community), community.id)
    assert refreshed_community.subscriptions_count == 0
    assert len(sends) == 1
    uri, body, key_id = sends[0]
    assert body['type'] == 'Accept'
    assert body['object']['id'] == activity['id']
    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.exception_message == 'Already a member, Accept re-sent'


def _seed_follow_of_feed(name='peerfeed', public=False, local=False, with_keys=False):
    """A remote follower and a feed. An Accept is signed with the feed's key, so pass `with_keys=True` where one is
    expected.
    """
    make_site()
    feed_instance = make_instance('feed.example')
    feed = make_feed(feed_instance, name, public=public, local=local, with_keys=with_keys)

    peer_instance = make_instance('peer.example')
    follower = make_user(peer_instance, 'alice')
    follower.ap_fetched_at = utcnow()

    db.session.commit()
    return follower, feed


def test_a_follow_of_a_non_public_feed_is_logged_and_gets_no_answer(app, db_session, monkeypatch):
    """A Reject would reveal that a private feed exists: a Follow of a feed nobody holds gets no answer either."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    follower, feed = _seed_follow_of_feed(local=True)  # only our own feed is answered

    activity = inbox_activity(follower, activity_type='Follow', object_uri=feed.ap_profile_id)

    dispatch(activity)

    assert sends == []
    assert FeedMember.query.filter_by(feed_id=feed.id, user_id=follower.id).first() is None
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Feed is not public'


def test_a_follow_of_a_public_feed_creates_membership_and_accepts(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    follower, feed = _seed_follow_of_feed(public=True, local=True, with_keys=True)

    activity = inbox_activity(follower, activity_type='Follow', object_uri=feed.ap_profile_id)
    follow_id = activity['id']

    dispatch(activity)

    db.session.expire_all()

    member = FeedMember.query.filter_by(user_id=follower.id, feed_id=feed.id).first()
    assert member is not None

    refreshed_feed = db.session.get(type(feed), feed.id)
    assert refreshed_feed.subscriptions_count == 1

    assert len(sends) == 1
    uri, body, key_id = sends[0]
    assert uri == follower.ap_inbox_url
    assert body['type'] == 'Accept'
    assert body['object']['id'] == follow_id
    assert body['actor'] == feed.public_url()
    assert key_id == f'{feed.public_url()}#main-key'

    log = ActivityPubLog.query.one()
    assert log.activity_type == 'Follow'
    assert log.result == 'success'


def test_a_follow_from_an_existing_feed_member_re_sends_the_accept(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    follower, feed = _seed_follow_of_feed(public=True, local=True, with_keys=True)
    db.session.add(FeedMember(user_id=follower.id, feed_id=feed.id))
    db.session.commit()

    activity = inbox_activity(follower, activity_type='Follow', object_uri=feed.ap_profile_id)

    dispatch(activity)

    db.session.expire_all()
    refreshed_feed = db.session.get(type(feed), feed.id)
    assert refreshed_feed.subscriptions_count == 0
    assert len(sends) == 1
    uri, body, key_id = sends[0]
    assert body['type'] == 'Accept'
    assert body['object']['id'] == activity['id']
    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.exception_message == 'Already a member, Accept re-sent'


def _seed_follow_of_local_user(manually_approves=False):
    """A remote follower and a local user with keys. `ap_profile_id` is set as registration does, since the Follow finds
    its target by it and `make_user` leaves it empty for a local user.
    """
    make_site()
    local_instance = make_instance('local.example')
    local_user = make_user(local_instance, 'bob', local=True, with_keys=True)
    local_user.ap_profile_id = f"https://{current_app.config['SERVER_NAME']}/u/{local_user.user_name}"
    local_user.ap_manually_approves_followers = manually_approves

    peer_instance = make_instance('peer.example')
    remote_user = make_user(peer_instance, 'alice')
    remote_user.ap_fetched_at = utcnow()

    db.session.commit()
    return remote_user, local_user


def test_a_follow_of_a_remote_target_resolved_as_user_is_refused_without_reply(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    make_site()
    target_instance = make_instance('target.example')
    target = make_user(target_instance, 'carol')
    target.ap_fetched_at = utcnow()
    peer_instance = make_instance('peer.example')
    follower = make_user(peer_instance, 'alice')
    follower.ap_fetched_at = utcnow()
    db.session.commit()

    activity = inbox_activity(follower, activity_type='Follow', object_uri=target.ap_profile_id)

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == 'Follow request for remote user received'
    assert sends == []


def test_a_follow_blocked_by_a_user_block_is_refused_without_reply(app, db_session, monkeypatch):
    """Three conditions share one refusal, so this test and the next two each check that only their own condition holds.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    remote_user, local_user = _seed_follow_of_local_user()
    make_user_block(local_user, remote_user)

    assert local_user.has_blocked_user(remote_user.id) is True
    assert local_user.has_blocked_instance(remote_user.instance_id) is False
    assert instance_banned(remote_user.instance.domain) is False

    activity = inbox_activity(remote_user, activity_type='Follow', object_uri=local_user.public_url())

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == 'Attempt to follow denied due to block'
    assert sends == []
    assert UserFollower.query.count() == 0


def test_a_follow_blocked_by_an_instance_block_is_refused_without_reply(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    remote_user, local_user = _seed_follow_of_local_user()
    make_instance_block(local_user, remote_user.instance)

    assert local_user.has_blocked_user(remote_user.id) is False
    assert local_user.has_blocked_instance(remote_user.instance_id) is True
    assert instance_banned(remote_user.instance.domain) is False

    activity = inbox_activity(remote_user, activity_type='Follow', object_uri=local_user.public_url())

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == 'Attempt to follow denied due to block'
    assert sends == []
    assert UserFollower.query.count() == 0


def test_a_follow_blocked_by_a_banned_instance_is_refused_without_reply(app, db_session, monkeypatch):
    """The actor lookup already refuses an actor from a banned instance, so the Follow arm's own check is reached only
    in allowlist mode, where that lookup asks the allowlist instead. Our own domain must be on the allowlist too, for
    the target to be found.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    remote_user, local_user = _seed_follow_of_local_user()

    set_setting('use_allowlist', True)
    db.session.add(AllowedInstances(domain=current_app.config['SERVER_NAME']))
    db.session.add(AllowedInstances(domain=remote_user.instance.domain))
    db.session.add(BannedInstances(domain=remote_user.instance.domain))
    db.session.commit()

    assert get_setting('use_allowlist') is True
    assert local_user.has_blocked_user(remote_user.id) is False
    assert local_user.has_blocked_instance(remote_user.instance_id) is False
    assert instance_banned(remote_user.instance.domain) is True

    activity = inbox_activity(remote_user, activity_type='Follow', object_uri=local_user.public_url())

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == 'Attempt to follow denied due to block'
    assert sends == []
    assert UserFollower.query.count() == 0


def test_a_follow_of_a_local_user_with_auto_accept_creates_an_inward_follower_and_accepts(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    remote_user, local_user = _seed_follow_of_local_user(manually_approves=False)
    assert local_user.ap_followers_url is None

    activity = inbox_activity(remote_user, activity_type='Follow', object_uri=local_user.public_url())
    follow_id = activity['id']

    dispatch(activity)

    db.session.expire_all()
    refreshed_local_user = db.session.get(type(local_user), local_user.id)

    follower_row = UserFollower.query.filter_by(
        local_user_id=local_user.id, remote_user_id=remote_user.id, is_inward=True).one()
    assert follower_row.is_accepted is True

    assert refreshed_local_user.ap_followers_url == refreshed_local_user.public_url() + '/followers'
    assert refreshed_local_user.unread_notifications == 1

    notification = Notification.query.filter_by(user_id=local_user.id, author_id=remote_user.id).one()
    assert notification.notif_type == NOTIF_FOLLOW
    assert notification.subtype == 'new_follower'

    assert len(sends) == 1
    uri, body, key_id = sends[0]
    assert uri == remote_user.ap_inbox_url
    assert body['type'] == 'Accept'
    assert body['object']['id'] == follow_id
    assert body['actor'] == local_user.public_url()
    assert key_id == f'{local_user.public_url()}#main-key'

    log = ActivityPubLog.query.one()
    assert log.activity_type == 'Follow'
    assert log.result == 'success'


def test_a_follow_of_a_local_user_keeps_an_existing_followers_url(app, db_session, monkeypatch):
    """The URL is filled in only when the user has none."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    record_sends(monkeypatch)
    remote_user, local_user = _seed_follow_of_local_user(manually_approves=False)
    local_user.ap_followers_url = 'https://elsewhere.example/followers-of-local'
    db.session.commit()

    dispatch(inbox_activity(remote_user, activity_type='Follow', object_uri=local_user.public_url()))

    db.session.expire_all()
    assert db.session.get(type(local_user), local_user.id).ap_followers_url == \
        'https://elsewhere.example/followers-of-local'
    assert UserFollower.query.filter_by(local_user_id=local_user.id, remote_user_id=remote_user.id,
                                        is_inward=True).one().is_accepted is True


def test_a_follow_of_a_local_user_needing_manual_approval_records_a_request_and_sends_nothing(
        app, db_session, monkeypatch):
    """A recorded request is logged as a success, though nobody has approved it yet."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    remote_user, local_user = _seed_follow_of_local_user(manually_approves=True)

    activity = inbox_activity(remote_user, activity_type='Follow', object_uri=local_user.public_url())

    dispatch(activity)

    db.session.expire_all()
    refreshed_local_user = db.session.get(type(local_user), local_user.id)

    follower_row = UserFollower.query.filter_by(
        local_user_id=local_user.id, remote_user_id=remote_user.id, is_inward=True).one()
    assert follower_row.is_accepted is None

    assert refreshed_local_user.unread_notifications == 1

    notification = Notification.query.filter_by(user_id=local_user.id, author_id=remote_user.id).one()
    assert notification.notif_type == NOTIF_FOLLOW_REQUEST
    assert notification.subtype == 'new_follower'

    assert sends == []

    log = ActivityPubLog.query.one()
    assert log.activity_type == 'Follow'
    assert log.result == 'success'


@pytest.mark.parametrize('manually_approves', [False, True])
def test_a_follow_never_records_is_accepted_false(app, db_session, monkeypatch, manually_approves):
    """False means the user rejected the follow, which a new Follow must never claim. A pending one is None."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    record_sends(monkeypatch)
    remote_user, local_user = _seed_follow_of_local_user(manually_approves=manually_approves)

    activity = inbox_activity(remote_user, activity_type='Follow', object_uri=local_user.public_url())

    dispatch(activity)

    follower_row = UserFollower.query.filter_by(
        local_user_id=local_user.id, remote_user_id=remote_user.id, is_inward=True).one()
    assert follower_row.is_accepted in (True, None)
    assert follower_row.is_accepted is not False


def test_a_follow_from_an_accepted_inward_follower_re_sends_the_accept(
        app, db_session, monkeypatch):
    """The Accept is repeated for a peer that lost it, with no second row."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    remote_user, local_user = _seed_follow_of_local_user()
    make_follow(local_user, remote_user, is_accepted=True, is_inward=True)

    activity = inbox_activity(remote_user, activity_type='Follow', object_uri=local_user.public_url())

    dispatch(activity)

    assert UserFollower.query.filter_by(
        local_user_id=local_user.id, remote_user_id=remote_user.id, is_inward=True).count() == 1
    assert len(sends) == 1
    uri, body, key_id = sends[0]
    assert body['type'] == 'Accept'
    assert body['object']['id'] == activity['id']
    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.exception_message == 'Already following, Accept re-sent'


def test_a_follow_from_a_pending_inward_follower_is_logged_and_ignored(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    remote_user, local_user = _seed_follow_of_local_user(manually_approves=True)
    make_follow(local_user, remote_user, is_accepted=None, is_inward=True)

    activity = inbox_activity(remote_user, activity_type='Follow', object_uri=local_user.public_url())

    dispatch(activity)

    assert UserFollower.query.filter_by(
        local_user_id=local_user.id, remote_user_id=remote_user.id, is_inward=True).count() == 1
    assert sends == []
    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Follow is still awaiting approval'


def test_a_follow_from_a_rejected_inward_follower_is_logged_and_ignored(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    remote_user, local_user = _seed_follow_of_local_user(manually_approves=True)
    make_follow(local_user, remote_user, is_accepted=False, is_inward=True)

    dispatch(inbox_activity(remote_user, activity_type='Follow', object_uri=local_user.public_url()))

    assert sends == []
    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Follow was rejected'


def test_the_follower_row_and_its_notification_both_land_under_a_direct_dispatch(
        app, db_session, monkeypatch):
    """The two rows are added through different sessions, the task's own and `db.session`. A direct dispatch makes these
    the same, so this test says nothing about processing inside a request, where they differ.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    sends = record_sends(monkeypatch)
    remote_user, local_user = _seed_follow_of_local_user(manually_approves=False)

    activity = inbox_activity(remote_user, activity_type='Follow', object_uri=local_user.public_url())

    dispatch(activity)

    assert UserFollower.query.filter_by(
        local_user_id=local_user.id, remote_user_id=remote_user.id, is_inward=True).count() == 1
    assert Notification.query.filter_by(user_id=local_user.id, author_id=remote_user.id).count() == 1
    assert len(sends) == 1
