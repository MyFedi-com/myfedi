"""What the inbox does with an Add or a Remove: a community put in or taken out of a feed, a post pinned or unpinned,
and a moderator made or demoted.

A feed's own activity comes announced by the feed. A community's is mostly announced by the community here, with the
moderator as the inner activity's actor. Its `target` names the community's featured collection (pinned posts) or its
moderators collection. A feed's Add also subscribes the feed's local members who chose that, and its Remove unsubscribes
those who joined through the feed and chose to leave with it.

`do_subscribe` is patched where it is defined, as the dispatcher reads it from that module. Counts start at a value
other than the column's default, so that a test cannot pass on the default alone.
"""

import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.constants import APLOG_REMOVE, SUBSCRIPTION_OWNER
from app.models import ActivityPubLog, CommunityJoinRequest, CommunityMember, FeedItem, InstanceRole, utcnow
from app.utils import community_membership
from tests.factories import (inbox_activity, make_community, make_community_join_request,
                             make_community_member, make_feed, make_feed_item, make_feed_member,
                             make_instance, make_post, make_user)
from sqlalchemy import inspect as sa_inspect

from tests.test_inbox_dispatch_follow import record_sends
from tests.test_inbox_dispatch_lock_delete import record_moderation
from tests.test_inbox_dispatch_preamble import dispatch

import app.community.subscribe as community_subscribe


def _seed_feed_with_local_auto_follow_member(host='peer.example'):
    """A feed that sends the activity, with one local member whose feed_auto_follow is on, as it is by default."""
    instance = make_instance(host)
    feed = make_feed(instance)
    member = make_user(None, 'localmember', local=True)
    make_feed_member(member, feed)
    return instance, feed, member


def test_an_add_whose_community_cannot_be_resolved_does_not_touch_feed_members(
        app, db_session, monkeypatch):
    """Without a community there is nothing to subscribe the members to."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, feed, member = _seed_feed_with_local_auto_follow_member()
    assert member.is_local() and member.feed_auto_follow

    # Only the Add's own lookup of the community is replaced, as it would fetch. The lookups that find the sender run
    # for real.
    real_find_actor_or_create_cached = activitypub_routes.find_actor_or_create_cached

    def _find(actor, create_if_not_found=True, community_only=False, feed_only=False):
        if create_if_not_found:  # the Add's own lookup
            return None
        return real_find_actor_or_create_cached(
            actor, create_if_not_found=create_if_not_found,
            community_only=community_only, feed_only=feed_only)

    monkeypatch.setattr(activitypub_routes, 'find_actor_or_create_cached', _find)

    do_subscribe_calls = []
    monkeypatch.setattr(
        community_subscribe, 'do_subscribe',
        lambda *args, **kwargs: do_subscribe_calls.append((args, kwargs)))

    inner_add = {
        'id': f'{feed.ap_profile_id}/activities/add1',
        'type': 'Add',
        'actor': feed.ap_profile_id,
        'object': {'id': 'https://unresolvable.example/c/ghost'},
        'target': feed.ap_profile_id,
    }
    activity = inbox_activity(feed, activity_type='Announce', object=inner_add)

    dispatch(activity)

    assert FeedItem.query.count() == 0
    assert do_subscribe_calls == []
    log = ActivityPubLog.query.one()
    assert log.activity_type == 'Add'
    assert log.result == 'failure'
    assert log.exception_message == 'Cannot find community to add to feed'


def test_the_feed_branchs_success_path_subscribes_non_owners_and_logs_success(
        app, db_session, monkeypatch):
    """The feed's owner is the account in feed.user_id. Here the owner is local with feed_auto_follow on, as the other
    member is, so only being the owner keeps them out. The community has no ap_id, so the handle for do_subscribe is
    built from its name and domain.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)

    instance = make_instance('peer.example')
    make_user(instance, 'community_owner')  # occupies user id=1 for make_community's hardcoded owner
    community = make_community(name='addedcomm', host='peer.example')
    community.ap_fetched_at = utcnow()
    db.session.commit()

    feed = make_feed(instance)
    feed.num_communities = 3
    db.session.commit()

    owner = make_user(instance, 'feedowner', local=True)
    feed.user_id = owner.id
    db.session.commit()
    make_feed_member(owner, feed)
    assert owner.is_local() and owner.feed_auto_follow

    nonowner = make_user(instance, 'feedmember', local=True)
    make_feed_member(nonowner, feed)
    assert nonowner.is_local() and nonowner.feed_auto_follow

    do_subscribe_calls = []
    monkeypatch.setattr(
        community_subscribe, 'do_subscribe',
        lambda *args, **kwargs: do_subscribe_calls.append((args, kwargs)))

    inner_add = {
        'id': f'{feed.ap_profile_id}/activities/add-success',
        'type': 'Add',
        'actor': feed.ap_profile_id,
        'object': {'id': community.ap_profile_id},
        'target': feed.ap_profile_id,
    }
    activity = inbox_activity(feed, activity_type='Announce', object=inner_add)

    dispatch(activity)

    # The dispatcher commits on a session of its own, so the rows held here are stale until they are expired.
    db.session.expire_all()

    assert FeedItem.query.filter_by(feed_id=feed.id, community_id=community.id).count() == 1
    assert feed.num_communities == 4
    assert community.ap_id is None
    assert do_subscribe_calls == [((f'{community.name}@test.piefed.local', nonowner.id), {'joined_via_feed': True})]
    log = ActivityPubLog.query.one()
    assert log.activity_type == 'Add'
    assert log.result == 'success'


def test_the_feed_branch_does_not_subscribe_members_who_are_remote_or_opted_out(
        app, db_session, monkeypatch):
    """A remote member's subscriptions are theirs to make on their own server."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    make_user(instance, 'community_owner')  # occupies user id=1 for make_community's hardcoded owner
    community = make_community(name='optoutcomm', host='peer.example')
    community.ap_fetched_at = utcnow()
    feed = make_feed(instance)
    db.session.commit()

    opted_out = make_user(instance, 'optedout', local=True)
    opted_out.feed_auto_follow = False
    remote_member = make_user(instance, 'remotemember')
    db.session.commit()
    make_feed_member(opted_out, feed)
    make_feed_member(remote_member, feed)

    do_subscribe_calls = []
    monkeypatch.setattr(
        community_subscribe, 'do_subscribe',
        lambda *args, **kwargs: do_subscribe_calls.append((args, kwargs)))

    inner_add = {
        'id': f'{feed.ap_profile_id}/activities/add-optout',
        'type': 'Add',
        'actor': feed.ap_profile_id,
        'object': {'id': community.ap_profile_id},
        'target': feed.ap_profile_id,
    }

    dispatch(inbox_activity(feed, activity_type='Announce', object=inner_add))

    assert do_subscribe_calls == []
    assert FeedItem.query.filter_by(feed_id=feed.id, community_id=community.id).count() == 1
    assert ActivityPubLog.query.one().result == 'success'


def _seed_community_with_mod_and_admin(host='peer.example', name='modcomm'):
    """A community with a moderator who is not an instance admin, and an instance admin who is not a moderator. Either
    one may moderate, so each needs a test of their own. The instance and a user come first, as make_community points at
    id 1 of each.
    """
    instance = make_instance(host)
    make_user(instance, 'community_owner')
    community = make_community(name=name, host=host)
    community.ap_fetched_at = utcnow()
    db.session.commit()

    moderator = make_user(instance, 'moduser')
    moderator.ap_fetched_at = utcnow()
    make_community_member(moderator, community, is_moderator=True)
    db.session.commit()

    admin = make_user(instance, 'adminuser')
    admin.ap_fetched_at = utcnow()
    db.session.add(InstanceRole(instance_id=community.instance_id, user_id=admin.id, role='admin'))
    db.session.commit()

    assert community.is_moderator(moderator) is True
    assert community.is_instance_admin(moderator) is False
    assert community.is_moderator(admin) is False
    assert community.is_instance_admin(admin) is True

    return instance, community, moderator, admin


def _add_from_community(community, mod, object_value, target=None, include_target=True):
    """An Add by `mod`, announced by `community`. `include_target=False` leaves the `target` key out."""
    inner_add = {
        'id': f'{community.ap_profile_id}/activities/add-{object_value[-6:] if isinstance(object_value, str) else "x"}',
        'type': 'Add',
        'actor': mod.ap_profile_id,
        'object': object_value,
    }
    if include_target:
        inner_add['target'] = target
    return inbox_activity(community, activity_type='Announce', object=inner_add)


def test_permission_denied_when_actor_is_neither_moderator_nor_instance_admin(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    make_user(instance, 'community_owner')
    community = make_community(name='denycomm', host='peer.example')
    community.ap_fetched_at = utcnow()
    db.session.commit()

    outsider = make_user(instance, 'outsider')
    outsider.ap_fetched_at = utcnow()
    db.session.commit()
    assert community.is_moderator(outsider) is False
    assert community.is_instance_admin(outsider) is False

    activity = _add_from_community(
        community, outsider, 'https://peer.example/post/does-not-matter',
        target=community.ap_profile_id + '/featured')

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Does not have permission'


def test_sticky_backfills_ap_featured_url_and_compares_case_insensitively(
        app, db_session, monkeypatch):
    """The community has no stored featured URL, so one is filled in before the comparison, and the target is in another
    case. The sender is the moderator who is not an instance admin.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='stickycomm1')
    assert community.ap_featured_url is None

    author = make_user(instance, 'postauthor')
    post = make_post(community, author, ap_id='https://peer.example/post/100')
    assert post.sticky is False

    expected_featured_url = community.ap_profile_id + '/featured'
    mismatched_case_target = expected_featured_url.upper()

    activity = _add_from_community(community, moderator, post.ap_id, target=mismatched_case_target)

    dispatch(activity)

    db.session.expire_all()
    assert community.ap_featured_url == expected_featured_url
    assert post.sticky is True

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_sticky_with_a_pre_set_featured_url_is_not_backfilled(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='stickycomm2')

    preset_featured_url = 'https://peer.example/c/stickycomm2/FEATURED'
    community.ap_featured_url = preset_featured_url
    db.session.commit()

    author = make_user(instance, 'postauthor2')
    post = make_post(community, author, ap_id='https://peer.example/post/101')

    activity = _add_from_community(community, admin, post.ap_id, target=preset_featured_url.lower())

    dispatch(activity)

    db.session.expire_all()
    assert community.ap_featured_url == preset_featured_url  # not filled in again
    assert post.sticky is True


def test_sticky_post_not_found_reports_cannot_find(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='stickycomm3')

    missing_object = 'https://peer.example/post/does-not-exist'
    activity = _add_from_community(
        community, moderator, missing_object, target=community.ap_profile_id + '/featured')

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Cannot find: ' + missing_object


def test_add_mod_creates_a_new_membership(app, db_session, monkeypatch):
    """The sender is the instance admin who is not a moderator."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='addmodcomm1')
    community.ap_moderators_url = community.ap_profile_id + '/moderators'
    db.session.commit()

    calls = record_moderation(monkeypatch, 'add_to_modlog')

    candidate = make_user(instance, 'newmodcandidate')
    candidate.ap_fetched_at = utcnow()
    db.session.commit()
    assert CommunityMember.query.filter_by(community_id=community.id, user_id=candidate.id).count() == 0

    activity = _add_from_community(
        community, admin, candidate.ap_profile_id, target=community.ap_moderators_url)

    dispatch(activity)

    membership = CommunityMember.query.filter_by(community_id=community.id, user_id=candidate.id).one()
    assert membership.is_moderator is True
    db.session.expire_all()
    assert (community.subscriptions_count, community.total_subscriptions_count) == (0, 1)   # a remote member more

    assert len(calls['add_to_modlog']) == 1
    args, kwargs = calls['add_to_modlog'][0]
    assert args[0] == 'add_mod'
    # The recorded rows belong to the dispatcher's session, which is closed by now, so reading an attribute would raise.
    # Their identity needs no session.
    assert sa_inspect(kwargs['actor']).identity[0] == admin.id
    assert sa_inspect(kwargs['target_user']).identity[0] == candidate.id
    assert sa_inspect(kwargs['community']).identity[0] == community.id

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_add_mod_flips_an_existing_membership_rather_than_duplicating_it(
        app, db_session, monkeypatch):
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='addmodcomm2')
    community.ap_moderators_url = community.ap_profile_id + '/moderators'
    db.session.commit()

    record_moderation(monkeypatch, 'add_to_modlog')

    candidate = make_user(instance, 'flipmodcandidate')
    candidate.ap_fetched_at = utcnow()
    make_community_member(candidate, community, is_moderator=False)

    activity = _add_from_community(
        community, moderator, candidate.ap_profile_id, target=community.ap_moderators_url)

    dispatch(activity)

    memberships = CommunityMember.query.filter_by(community_id=community.id, user_id=candidate.id).all()
    assert len(memberships) == 1
    assert memberships[0].is_moderator is True


def test_add_mod_unresolvable_actor_reports_cannot_find(app, db_session, monkeypatch):
    """Only the lookup of the ghost account is replaced. The others run for real."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='addmodcomm3')
    community.ap_moderators_url = community.ap_profile_id + '/moderators'
    db.session.commit()

    ghost_url = 'https://unresolvable.example/u/ghost'
    real_find_actor_or_create_cached = activitypub_routes.find_actor_or_create_cached

    def _find(actor, create_if_not_found=True, community_only=False, feed_only=False):
        if actor == ghost_url:
            return None
        return real_find_actor_or_create_cached(
            actor, create_if_not_found=create_if_not_found,
            community_only=community_only, feed_only=feed_only)

    monkeypatch.setattr(activitypub_routes, 'find_actor_or_create_cached', _find)

    activity = _add_from_community(
        community, moderator, ghost_url, target=community.ap_moderators_url)

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Cannot find: ' + ghost_url


def test_unknown_target_for_add(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='unknowntargetcomm')
    community.ap_moderators_url = community.ap_profile_id + '/moderators'
    db.session.commit()

    activity = _add_from_community(
        community, moderator, 'https://peer.example/whatever',
        target='https://peer.example/c/unknowntargetcomm/something-else')

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Unknown target for Add'


def test_a_target_omitted_entirely_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='notargetcomm')

    activity = _add_from_community(
        community, moderator, 'https://peer.example/whatever', include_target=False)

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Add has no target'



def test_add_with_neither_community_nor_feed_resolvable_is_refused(app, db_session, monkeypatch):
    """Sent directly by a person, and nothing in the activity names a community."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    sender = make_user(instance, 'aloneuser')
    sender.ap_fetched_at = utcnow()
    db.session.commit()

    activity = inbox_activity(sender, activity_type='Add',
                              object={'id': 'https://peer.example/objects/whatever'})

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Add: cannot find community or feed'


def test_a_remove_for_a_community_not_in_the_feed_is_a_logged_no_op(app, db_session, monkeypatch):
    """The feed's count of communities must not go down for a removal that did not happen."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)

    instance = make_instance('peer.example')
    make_user(instance, 'community_owner')  # occupies user id=1 for make_community's hardcoded owner
    community = make_community(name='neverinfeed', host='peer.example')
    community.ap_fetched_at = utcnow()
    db.session.commit()

    feed = make_feed(instance)
    feed.num_communities = 3
    db.session.commit()

    assert FeedItem.query.filter_by(feed_id=feed.id, community_id=community.id).count() == 0

    inner_remove = {
        'id': f'{feed.ap_profile_id}/activities/remove-noop',
        'type': 'Remove',
        'actor': feed.ap_profile_id,
        'object': {'id': community.ap_profile_id},
        'target': feed.ap_profile_id,
    }
    activity = inbox_activity(feed, activity_type='Announce', object=inner_remove)

    dispatch(activity)

    db.session.expire_all()

    assert FeedItem.query.filter_by(feed_id=feed.id, community_id=community.id).count() == 0
    assert feed.num_communities == 3
    log = ActivityPubLog.query.one()
    assert log.activity_type == 'Remove'
    assert log.result == 'ignored'
    assert log.exception_message == 'Community is not in feed'


def test_a_remove_whose_community_cannot_be_resolved_is_logged(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, feed, member = _seed_feed_with_local_auto_follow_member()
    real_find_actor_or_create_cached = activitypub_routes.find_actor_or_create_cached

    def _find(actor, create_if_not_found=True, community_only=False, feed_only=False):
        if create_if_not_found:  # the Remove's own lookup
            return None
        return real_find_actor_or_create_cached(
            actor, create_if_not_found=create_if_not_found,
            community_only=community_only, feed_only=feed_only)

    monkeypatch.setattr(activitypub_routes, 'find_actor_or_create_cached', _find)

    inner_remove = {
        'id': f'{feed.ap_profile_id}/activities/remove-ghost',
        'type': 'Remove',
        'actor': feed.ap_profile_id,
        'object': {'id': 'https://unresolvable.example/c/ghost'},
        'target': feed.ap_profile_id,
    }
    dispatch(inbox_activity(feed, activity_type='Announce', object=inner_remove))

    log = ActivityPubLog.query.one()
    assert log.activity_type == 'Remove'
    assert log.result == 'failure'
    assert log.exception_message == 'Cannot find community to remove from feed'


def test_a_remove_skips_a_feed_member_with_no_community_membership(
        app, db_session, monkeypatch):
    """A feed member need not have joined every community in the feed. The community is remote, so a member who was not
    skipped would show as an Undo sent to it.
    """
    instance = make_instance('peer.example')
    make_user(instance, 'community_owner')  # occupies user id=1 for make_community's hardcoded owner
    community = make_community(name='straymembercomm', host='peer.example')
    community.ap_fetched_at = utcnow()
    community.ap_id = 'straymembercomm@peer.example'  # make this community non-local
    community.subscriptions_count = 2
    db.session.commit()
    assert community.is_local() is False

    feed = make_feed(instance)
    make_feed_item(feed, community)
    feed.num_communities = 1
    db.session.commit()

    owner = make_user(instance, 'feedowner', local=True)
    feed.user_id = owner.id
    db.session.commit()
    make_feed_member(owner, feed)

    stray = make_user(instance, 'strayfeedmember', local=True)
    stray.feed_auto_leave = True  # the column defaults to False
    db.session.commit()
    make_feed_member(stray, feed)
    assert stray.is_local() and stray.feed_auto_leave
    assert CommunityMember.query.filter_by(user_id=stray.id, community_id=community.id).count() == 0

    sends = record_sends(monkeypatch)

    inner_remove = {
        'id': f'{feed.ap_profile_id}/activities/remove-straymember',
        'type': 'Remove',
        'actor': feed.ap_profile_id,
        'object': {'id': community.ap_profile_id},
        'target': feed.ap_profile_id,
    }
    activity = inbox_activity(feed, activity_type='Announce', object=inner_remove)

    dispatch(activity)

    db.session.expire_all()

    assert CommunityMember.query.filter_by(user_id=stray.id, community_id=community.id).count() == 0
    assert sends == []
    assert community.subscriptions_count == 2

    assert FeedItem.query.filter_by(feed_id=feed.id, community_id=community.id).count() == 0
    assert feed.num_communities == 0


# fm_user.public_url(), read directly off the User row.


def _seed_removable_feed_community(host='peer.example', name='removecomm', instance_domain=None):
    """A community that is in a feed. `instance_domain` puts the community's instance row on a domain other than the
    host in its own address.
    """
    instance = make_instance(instance_domain or host)
    make_user(instance, 'community_owner')  # occupies user id=1 for make_community's hardcoded owner
    community = make_community(name=name, host=host)
    community.ap_fetched_at = utcnow()
    db.session.commit()

    feed = make_feed(instance)
    make_feed_item(feed, community)
    feed.num_communities = 1
    db.session.commit()

    return instance, community, feed


def _make_would_proceed_feed_member(name, instance, feed, community, local=True, feed_auto_leave=True):
    """A feed member whom the Remove would unsubscribe: local, not the feed's owner, with feed_auto_leave on, and a
    member of the community who joined through a feed and does not own it. Each skip test changes one of these.
    """
    member = make_user(instance, name, local=local)
    member.feed_auto_leave = feed_auto_leave
    db.session.commit()
    make_feed_member(member, feed)
    cm = make_community_member(member, community, is_moderator=False)
    cm.joined_via_feed = True
    db.session.commit()
    return member, cm


def _remove_activity_for(feed, community):
    inner_remove = {
        'id': f'{feed.ap_profile_id}/activities/remove-{community.name}',
        'type': 'Remove',
        'actor': feed.ap_profile_id,
        'object': {'id': community.ap_profile_id},
        'target': feed.ap_profile_id,
    }
    return inbox_activity(feed, activity_type='Announce', object=inner_remove)


def test_remove_loop_skips_the_feed_owner_who_would_otherwise_proceed(app, db_session, monkeypatch):
    """Nothing but being the feed's owner keeps this member subscribed."""
    instance, community, feed = _seed_removable_feed_community(name='ownerskipcomm')
    community.subscriptions_count = 1
    db.session.commit()

    owner, cm = _make_would_proceed_feed_member('feedowner', instance, feed, community)
    feed.user_id = owner.id
    db.session.commit()
    assert owner.id == feed.user_id
    assert owner.is_local() and owner.feed_auto_leave
    assert cm.joined_via_feed is True and cm.is_owner is False

    sends = record_sends(monkeypatch)

    activity = _remove_activity_for(feed, community)
    dispatch(activity)

    db.session.expire_all()

    assert CommunityMember.query.filter_by(user_id=owner.id, community_id=community.id).count() == 1
    assert sends == []
    assert community.subscriptions_count == 1

    assert FeedItem.query.filter_by(feed_id=feed.id, community_id=community.id).count() == 0
    assert feed.num_communities == 0


def test_remove_loop_skips_a_nonlocal_feed_member_who_would_otherwise_proceed(
        app, db_session, monkeypatch):
    """Nothing but being remote keeps this member subscribed."""
    instance, community, feed = _seed_removable_feed_community(name='remoteskipcomm')

    owner = make_user(instance, 'feedowner', local=True)
    feed.user_id = owner.id
    db.session.commit()
    make_feed_member(owner, feed)

    remote_member, cm = _make_would_proceed_feed_member(
        'remotefeedmember', instance, feed, community, local=False)
    assert remote_member.id != feed.user_id
    assert remote_member.is_local() is False
    assert remote_member.feed_auto_leave is True
    assert cm.joined_via_feed is True

    sends = record_sends(monkeypatch)

    activity = _remove_activity_for(feed, community)
    dispatch(activity)

    db.session.expire_all()

    assert CommunityMember.query.filter_by(
        user_id=remote_member.id, community_id=community.id).count() == 1
    assert sends == []


def test_remove_loop_skips_a_member_with_feed_auto_leave_false(app, db_session, monkeypatch):
    """Nothing but the setting keeps this member subscribed."""
    instance, community, feed = _seed_removable_feed_community(name='autoleaveskipcomm')

    owner = make_user(instance, 'feedowner', local=True)
    feed.user_id = owner.id
    db.session.commit()
    make_feed_member(owner, feed)

    stayer, cm = _make_would_proceed_feed_member(
        'stayingfeedmember', instance, feed, community, feed_auto_leave=False)
    assert stayer.id != feed.user_id
    assert stayer.is_local() is True
    assert stayer.feed_auto_leave is False
    assert cm.joined_via_feed is True

    sends = record_sends(monkeypatch)

    activity = _remove_activity_for(feed, community)
    dispatch(activity)

    db.session.expire_all()

    assert CommunityMember.query.filter_by(
        user_id=stayer.id, community_id=community.id).count() == 1
    assert sends == []


def test_remove_proceeds_for_a_local_community_and_sends_nothing(app, db_session, monkeypatch):
    """The membership and the join request both go. A local community needs no Undo sent to it."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, feed = _seed_removable_feed_community(name='localproceedcomm')
    community.subscriptions_count = 1
    db.session.commit()
    assert community.is_local() is True

    owner = make_user(instance, 'feedowner', local=True)
    feed.user_id = owner.id
    db.session.commit()
    make_feed_member(owner, feed)

    member, cm = _make_would_proceed_feed_member('localproceedmember', instance, feed, community)
    make_community_join_request(member, community, joined_via_feed=True)

    sends = record_sends(monkeypatch)

    activity = _remove_activity_for(feed, community)
    dispatch(activity)

    db.session.expire_all()

    assert sends == []

    assert FeedItem.query.filter_by(feed_id=feed.id, community_id=community.id).count() == 0
    assert feed.num_communities == 0

    assert CommunityMember.query.filter_by(
        user_id=member.id, community_id=community.id).count() == 0
    assert CommunityJoinRequest.query.filter_by(
        user_id=member.id, community_id=community.id).count() == 0
    assert community.subscriptions_count == 0

    # The removal, then the member's unsubscription.
    logs = ActivityPubLog.query.order_by(ActivityPubLog.id).all()
    assert [log.exception_message for log in logs] == [
        None, f'{member.user_name} auto-unfollowed {community.ap_public_url} during a feed/remove']


def _seed_remote_removable_feed_community(host='peer.example', name='remoteproceedcomm',
                                          instance_domain=None):
    """`_seed_removable_feed_community`, with an `ap_id` on another host, which makes the community remote, and an
    inbox.
    """
    instance, community, feed = _seed_removable_feed_community(
        host=host, name=name, instance_domain=instance_domain)
    community.ap_id = f'{name}@{host}'
    community.ap_inbox_url = f'https://{host}/c/{name}/inbox'
    db.session.commit()
    assert community.is_local() is False
    return instance, community, feed


def test_remove_sends_an_undo_wrapping_a_follow_for_a_remote_community(app, db_session, monkeypatch):
    """The body is asserted and not only that something was sent, as the peer has to understand it."""
    instance, community, feed = _seed_remote_removable_feed_community()
    community.subscriptions_count = 1
    db.session.commit()
    assert instance.gone_forever is False

    owner = make_user(instance, 'feedowner', local=True)
    feed.user_id = owner.id
    db.session.commit()
    make_feed_member(owner, feed)

    member, cm = _make_would_proceed_feed_member('undomember', instance, feed, community)

    sends = record_sends(monkeypatch)

    activity = _remove_activity_for(feed, community)
    dispatch(activity)

    db.session.expire_all()

    assert len(sends) == 1
    uri, body, key_id = sends[0]
    assert uri == community.ap_inbox_url
    assert body['type'] == 'Undo'
    assert body['object']['type'] == 'Follow'
    assert body['actor'] == member.public_url()
    assert body['object']['object'] == community.public_url()
    assert key_id == member.public_url() + '#main-key'

    assert CommunityMember.query.filter_by(
        user_id=member.id, community_id=community.id).count() == 0
    assert community.subscriptions_count == 0


def test_a_feeds_remove_of_a_community_it_never_listed_unsubscribes_nobody(app, db_session, monkeypatch):
    """A member who joined the community through another feed, or through this one before an earlier removal, keeps the
    membership, and no Undo is sent.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, feed = _seed_remote_removable_feed_community()
    FeedItem.query.filter_by(feed_id=feed.id, community_id=community.id).delete()
    community.subscriptions_count = 1
    db.session.commit()
    member, cm = _make_would_proceed_feed_member('keptmember', instance, feed, community)
    sends = record_sends(monkeypatch)

    dispatch(_remove_activity_for(feed, community))

    db.session.expire_all()
    assert sends == []
    assert CommunityMember.query.filter_by(user_id=member.id, community_id=community.id).count() == 1
    assert community.subscriptions_count == 1
    log = ActivityPubLog.query.one()
    assert (log.activity_type, log.result, log.exception_message) == ('Remove', 'ignored', 'Community is not in feed')


def test_remove_sends_nothing_when_the_remote_instance_is_gone_forever(app, db_session, monkeypatch):
    """The membership is deleted all the same."""
    instance, community, feed = _seed_remote_removable_feed_community(name='goneforevercomm')
    instance.gone_forever = True
    community.subscriptions_count = 1
    db.session.commit()

    owner = make_user(instance, 'feedowner', local=True)
    feed.user_id = owner.id
    db.session.commit()
    make_feed_member(owner, feed)

    member, cm = _make_would_proceed_feed_member('goneforevermember', instance, feed, community)

    sends = record_sends(monkeypatch)

    activity = _remove_activity_for(feed, community)
    dispatch(activity)

    db.session.expire_all()

    assert sends == []
    assert CommunityMember.query.filter_by(
        user_id=member.id, community_id=community.id).count() == 0
    assert community.subscriptions_count == 0


def test_remove_uses_the_join_requests_uuid_as_the_follow_id(app, db_session, monkeypatch):
    """The Undo must name the Follow by the id it was sent with, whatever the peer."""
    instance, community, feed = _seed_remote_removable_feed_community(
        host='peer.example', name='ovostjoincomm', instance_domain='other-peer.example')
    assert community.instance.domain == 'other-peer.example'

    owner = make_user(instance, 'feedowner', local=True)
    feed.user_id = owner.id
    db.session.commit()
    make_feed_member(owner, feed)

    member, cm = _make_would_proceed_feed_member('ovostjoinmember', instance, feed, community)
    join_request = make_community_join_request(member, community, joined_via_feed=True)
    # Read before the dispatch, which deletes the row.
    expected_join_request_uuid = join_request.uuid

    sends = record_sends(monkeypatch)

    activity = _remove_activity_for(feed, community)
    dispatch(activity)

    expected_follow_id = f"{app.config['SERVER_URL']}/activities/follow/{expected_join_request_uuid}"
    assert len(sends) == 1
    _uri, body, _key_id = sends[0]
    assert body['object']['id'] == expected_follow_id


def test_remove_keeps_the_generated_follow_id_when_no_join_request_exists(
        app, db_session, monkeypatch):
    """There is no original id to reuse. `gibberish` is patched so that the generated one is known."""
    instance, community, feed = _seed_remote_removable_feed_community(
        host='peer.example', name='ovostnojoincomm', instance_domain='other-peer.example')
    assert community.instance.domain == 'other-peer.example'

    owner = make_user(instance, 'feedowner', local=True)
    feed.user_id = owner.id
    db.session.commit()
    make_feed_member(owner, feed)

    member, cm = _make_would_proceed_feed_member('ovostnojoinmember', instance, feed, community)
    assert CommunityJoinRequest.query.filter_by(
        user_id=member.id, community_id=community.id).count() == 0

    monkeypatch.setattr('app.utils.gibberish', lambda length=10: 'fixedgibberish')

    sends = record_sends(monkeypatch)

    activity = _remove_activity_for(feed, community)
    dispatch(activity)

    expected_follow_id = f"{app.config['SERVER_URL']}/activities/follow/fixedgibberish"
    assert len(sends) == 1
    _uri, body, _key_id = sends[0]
    assert body['object']['id'] == expected_follow_id


def _remove_from_community(community, mod, object_value, target=None, include_target=True):
    """A Remove by `mod`, announced by `community`. `include_target=False` leaves the `target` key out."""
    inner_remove = {
        'id': f'{community.ap_profile_id}/activities/remove-{object_value[-6:] if isinstance(object_value, str) else "x"}',
        'type': 'Remove',
        'actor': mod.ap_profile_id,
        'object': object_value,
    }
    if include_target:
        inner_remove['target'] = target
    return inbox_activity(community, activity_type='Announce', object=inner_remove)


def test_remove_permission_denied_is_logged_as_a_remove(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    make_user(instance, 'community_owner')
    community = make_community(name='removedenycomm', host='peer.example')
    community.ap_fetched_at = utcnow()
    db.session.commit()

    outsider = make_user(instance, 'removeoutsider')
    outsider.ap_fetched_at = utcnow()
    db.session.commit()
    assert community.is_moderator(outsider) is False
    assert community.is_instance_admin(outsider) is False

    activity = _remove_from_community(
        community, outsider, 'https://peer.example/post/does-not-matter',
        target=community.ap_profile_id + '/featured')

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Does not have permission'
    assert log.activity_type == APLOG_REMOVE[1]


def test_remove_unsticky_with_a_pre_set_featured_url_is_not_backfilled(app, db_session, monkeypatch):
    """A peer's featured collection need not be at `/featured`. Its stored URL must survive, and still be what the
    target is compared with.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='removestickycomm2')
    preset_featured_url = 'https://peer.example/c/removestickycomm2/PINNED'
    community.ap_featured_url = preset_featured_url
    author = make_user(instance, 'removepostauthor2')
    post = make_post(community, author, ap_id='https://peer.example/post/201')
    post.sticky = True
    db.session.commit()

    dispatch(_remove_from_community(community, moderator, post.ap_id, target=preset_featured_url.lower()))

    db.session.expire_all()
    assert community.ap_featured_url == preset_featured_url
    assert post.sticky is False
    assert ActivityPubLog.query.one().result == 'success'


def test_remove_unsticky_backfills_ap_featured_url_and_compares_case_insensitively(
        app, db_session, monkeypatch):
    """The community has no stored featured URL, so one is filled in before the comparison, and the target is in another
    case. The sender is the moderator who is not an instance admin.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='removestickycomm1')
    assert community.ap_featured_url is None

    author = make_user(instance, 'removepostauthor')
    post = make_post(community, author, ap_id='https://peer.example/post/200')
    post.sticky = True
    db.session.commit()

    expected_featured_url = community.ap_profile_id + '/featured'
    mismatched_case_target = expected_featured_url.upper()

    activity = _remove_from_community(community, moderator, post.ap_id, target=mismatched_case_target)

    dispatch(activity)

    db.session.expire_all()
    assert community.ap_featured_url == expected_featured_url
    assert post.sticky is False

    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.activity_type == 'Remove'


def test_remove_unsticky_post_not_found_reports_cannot_find(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='removestickycomm2')

    missing_object = 'https://peer.example/post/does-not-exist-remove'
    activity = _remove_from_community(
        community, moderator, missing_object, target=community.ap_profile_id + '/featured')

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Cannot find: ' + missing_object
    assert log.activity_type == 'Remove'


def test_remove_mod_flips_an_existing_membership_to_false(app, db_session, monkeypatch):
    """The sender is the instance admin who is not a moderator."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='removemodcomm1')
    community.ap_moderators_url = community.ap_profile_id + '/moderators'
    db.session.commit()

    calls = record_moderation(monkeypatch, 'add_to_modlog')

    old_mod = make_user(instance, 'oldmodcandidate')
    old_mod.ap_fetched_at = utcnow()
    membership = make_community_member(old_mod, community, is_moderator=True)
    db.session.commit()
    assert membership.is_moderator is True

    activity = _remove_from_community(
        community, admin, old_mod.ap_profile_id, target=community.ap_moderators_url)

    dispatch(activity)

    db.session.expire_all()
    refreshed = CommunityMember.query.filter_by(community_id=community.id, user_id=old_mod.id).one()
    assert refreshed.is_moderator is False

    assert len(calls['add_to_modlog']) == 1
    args, kwargs = calls['add_to_modlog'][0]
    assert args[0] == 'remove_mod'
    assert sa_inspect(kwargs['actor']).identity[0] == admin.id
    assert sa_inspect(kwargs['target_user']).identity[0] == old_mod.id
    assert sa_inspect(kwargs['community']).identity[0] == community.id

    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.activity_type == 'Remove'


def test_remove_mod_unresolvable_actor_reports_cannot_find(app, db_session, monkeypatch):
    """Only the lookup of the ghost account is replaced. The others run for real."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='removemodcomm2')
    community.ap_moderators_url = community.ap_profile_id + '/moderators'
    db.session.commit()

    ghost_url = 'https://unresolvable.example/u/removeghost'
    real_find_actor_or_create_cached = activitypub_routes.find_actor_or_create_cached

    def _find(actor, create_if_not_found=True, community_only=False, feed_only=False):
        if actor == ghost_url:
            return None
        return real_find_actor_or_create_cached(
            actor, create_if_not_found=create_if_not_found,
            community_only=community_only, feed_only=feed_only)

    monkeypatch.setattr(activitypub_routes, 'find_actor_or_create_cached', _find)

    activity = _remove_from_community(
        community, moderator, ghost_url, target=community.ap_moderators_url)

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Cannot find: ' + ghost_url
    assert log.activity_type == APLOG_REMOVE[1]


def test_remove_mod_without_existing_membership_writes_no_modlog(
        app, db_session, monkeypatch):
    """The modlog must not record a demotion that did not happen. This path writes no row to the activity log either."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='removemodcomm3')
    community.ap_moderators_url = community.ap_profile_id + '/moderators'
    db.session.commit()

    calls = record_moderation(monkeypatch, 'add_to_modlog')

    old_mod = make_user(instance, 'membershiplessoldmod')
    old_mod.ap_fetched_at = utcnow()
    db.session.commit()
    assert CommunityMember.query.filter_by(community_id=community.id, user_id=old_mod.id).count() == 0

    activity = _remove_from_community(
        community, moderator, old_mod.ap_profile_id, target=community.ap_moderators_url)

    dispatch(activity)

    assert CommunityMember.query.filter_by(community_id=community.id, user_id=old_mod.id).count() == 0

    assert calls['add_to_modlog'] == []

    assert ActivityPubLog.query.count() == 0


def test_remove_unknown_target(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='removeunknowntargetcomm')
    community.ap_moderators_url = community.ap_profile_id + '/moderators'
    db.session.commit()

    activity = _remove_from_community(
        community, moderator, 'https://peer.example/whatever-remove',
        target='https://peer.example/c/removeunknowntargetcomm/something-else')

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Unknown target for Remove'
    assert log.activity_type == APLOG_REMOVE[1]


def test_remove_target_omitted_entirely_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, moderator, admin = _seed_community_with_mod_and_admin(name='removenotargetcomm')

    activity = _remove_from_community(
        community, moderator, 'https://peer.example/whatever-remove', include_target=False)

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Remove has no target'



def test_remove_with_neither_community_nor_feed_resolvable_is_refused(
        app, db_session, monkeypatch):
    """Sent directly by a person, and nothing in the activity names a community."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    sender = make_user(instance, 'removealoneuser')
    sender.ap_fetched_at = utcnow()
    db.session.commit()

    activity = inbox_activity(sender, activity_type='Remove',
                              object={'id': 'https://peer.example/objects/whatever-remove'})

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Remove: cannot find community or feed'
    assert log.activity_type == APLOG_REMOVE[1]


def test_remove_loop_skips_a_community_owner_via_the_subscription_owner_term(
        app, db_session, monkeypatch):
    """Nothing but owning the community keeps this member subscribed. An owner must not be made to leave by a feed."""
    instance, community, feed = _seed_removable_feed_community(name='communityownerskipcomm')
    community.subscriptions_count = 1
    db.session.commit()

    feed_owner = make_user(instance, 'feedownerforownerskip', local=True)
    feed.user_id = feed_owner.id
    db.session.commit()
    make_feed_member(feed_owner, feed)

    community_owner, cm = _make_would_proceed_feed_member(
        'communityownermember', instance, feed, community)
    cm.is_owner = True
    db.session.commit()

    assert community_owner.id != feed.user_id
    assert community_owner.is_local() is True
    assert community_owner.feed_auto_leave is True
    assert cm.joined_via_feed is True
    assert community_membership(community_owner, community) == SUBSCRIPTION_OWNER

    sends = record_sends(monkeypatch)

    activity = _remove_activity_for(feed, community)
    dispatch(activity)

    db.session.expire_all()

    assert CommunityMember.query.filter_by(
        user_id=community_owner.id, community_id=community.id).count() == 1
    assert sends == []
    assert community.subscriptions_count == 1

    assert FeedItem.query.filter_by(feed_id=feed.id, community_id=community.id).count() == 0
    assert feed.num_communities == 0


def test_remove_loop_skips_a_feed_member_whose_membership_was_not_joined_via_feed(
        app, db_session, monkeypatch):
    """The member is built here, as `_make_would_proceed_feed_member` always sets joined_via_feed. Someone who joined
    the community by themselves must not lose it with the feed.
    """
    instance, community, feed = _seed_removable_feed_community(name='notviafeedcomm')
    community.subscriptions_count = 2
    db.session.commit()

    feed_owner = make_user(instance, 'feedownerfornotviafeed', local=True)
    feed.user_id = feed_owner.id
    db.session.commit()
    make_feed_member(feed_owner, feed)

    member = make_user(instance, 'notviafeedmember', local=True)
    member.feed_auto_leave = True  # the column defaults to False
    db.session.commit()
    make_feed_member(member, feed)
    cm = make_community_member(member, community, is_moderator=False)

    assert member.id != feed.user_id
    assert member.is_local() is True
    assert member.feed_auto_leave is True
    assert cm.joined_via_feed is False
    assert community_membership(member, community) != SUBSCRIPTION_OWNER

    sends = record_sends(monkeypatch)

    activity = _remove_activity_for(feed, community)
    dispatch(activity)

    db.session.expire_all()

    assert CommunityMember.query.filter_by(
        user_id=member.id, community_id=community.id).count() == 1
    assert sends == []
    assert community.subscriptions_count == 2


@pytest.mark.parametrize('activity_type', ['Add', 'Remove'])
def test_a_moderator_change_reaches_a_local_community_with_no_stored_moderators_url(app, db_session, monkeypatch,
                                                                                     activity_type):
    """A community made through the API has none stored, so the target is compared with the collection id that its Group
    document publishes.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *args, **kwargs: None)
    record_moderation(monkeypatch, 'add_to_modlog')
    instance = make_instance('peer.example')
    make_user(instance, 'community_owner')
    community = make_community(name='apimade')   # local, and no ap_moderators_url, as the API makes it
    assert community.ap_moderators_url is None
    moderator, candidate = make_user(instance, 'moderator'), make_user(instance, 'candidate')
    for user in (moderator, candidate):
        user.ap_fetched_at = utcnow()
    make_community_member(moderator, community, is_moderator=True)
    make_community_member(candidate, community, is_moderator=activity_type == 'Remove')
    db.session.commit()

    dispatch({'id': f'https://peer.example/activities/{activity_type.lower()}/1', 'type': activity_type,
              'actor': moderator.ap_profile_id, 'object': candidate.ap_profile_id,
              'target': 'https://test.piefed.local/c/apimade/moderators', 'audience': community.ap_profile_id,
              'to': ['https://www.w3.org/ns/activitystreams#Public'], 'cc': [community.ap_profile_id]})

    assert [(row.result, row.exception_message) for row in ActivityPubLog.query.all()] == [('success', None)]
    membership = CommunityMember.query.filter_by(community_id=community.id, user_id=candidate.id).one()
    assert membership.is_moderator is (activity_type == 'Add')
