"""The inbox dispatcher's Block arm. One activity type carries three meanings, told apart by `target`: a site ban (the
target is a site's address), a community ban (the target is a community), and one person blocking another (no target, as
Mastodon sends it). The Undo of a person's Block is here too.

Tests that only care who was called use `record_moderation` to double `ban_user` and the remove-data functions. Two
methods share a name: `User.is_instance_admin()` asks about the user's own instance and guards site bans, while
`Community.is_instance_admin(user)` asks about the community's instance and guards community bans.
"""

import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import inspect as sa_inspect

from app import db
from app.models import ActivityPubLog, InstanceBan, InstanceRole, User, UserBlock, utcnow
from tests.factories import inbox_activity, make_community, make_community_member, make_instance, \
    make_user, make_user_block, seed_community_owner
from tests.test_inbox_dispatch_lock_delete import record_moderation
from tests.test_inbox_dispatch_preamble import dispatch


def test_cc_is_emptied_when_not_announced_and_storing_json_and_unknown_blocked_is_ignored(
        app, db_session, monkeypatch):
    """A Block sent directly can carry a very long `cc` list of instances, which must not reach the stored log. An
    unknown blocked user is the shortest path to a log row that stores the activity.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    blocker = make_user(instance, 'admin')
    blocker.ap_fetched_at = utcnow()
    db.session.commit()

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri='https://peer.example/users/nobody',
                              cc=['https://a.example/inbox', 'https://b.example/inbox',
                                  'https://c.example/inbox'])

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Does not exist here'

    stored = json.loads(log.activity_json)
    assert stored['cc'] == []


def test_an_embedded_object_is_read_by_its_id(app, db_session, monkeypatch):
    """ActivityStreams lets `object` embed the blocked actor instead of naming it by URI. Only the id is read; nothing
    else the embedding claims is trusted.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    blocker = make_user(instance, 'blocker')
    blocker.ap_fetched_at = utcnow()
    victim = make_user(instance, 'victim')
    db.session.commit()

    activity = inbox_activity(blocker, activity_type='Block',
                              object={'id': victim.ap_profile_id.upper(), 'type': 'Person', 'name': 'not read'})

    dispatch(activity)

    UserBlock.query.filter_by(blocker_id=blocker.id, blocked_id=victim.id).one()
    log = ActivityPubLog.query.one()
    assert (log.activity_type, log.result) == ('User Block', 'success')


@pytest.mark.parametrize('blocked', [{'type': 'Person'}, {'id': 7}, ['https://peer.example/users/victim'], None, 7],
                         ids=['a dict without an id', 'a dict whose id is no string', 'a list', 'null', 'a number'])
def test_an_object_that_names_no_actor_is_refused_before_any_lookup(app, db_session, monkeypatch, blocked):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    blocker = make_user(instance, 'admin')
    blocker.ap_fetched_at = utcnow()
    make_user(instance, 'victim')
    db.session.commit()

    activity = inbox_activity(blocker, activity_type='Block')
    activity['object'] = blocked

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Block object is not an actor ID'
    assert UserBlock.query.count() == 0


def _seed_site_ban_blocker(instance_domain='peer.example', grant_admin=True):
    """A remote user who sends the Block, and their instance. `grant_admin` makes them an admin of that instance, which
    a site ban requires.
    """
    instance = make_instance(instance_domain)
    blocker = make_user(instance, 'admin')
    blocker.ap_fetched_at = utcnow()
    if grant_admin:
        db.session.add(InstanceRole(instance_id=instance.id, user_id=blocker.id, role='admin'))
    db.session.commit()
    return instance, blocker


def _stamp_local_ap_profile_id(app, user):
    """Give a local user the `ap_profile_id` that registration sets and `make_user` does not. The Block arm finds the
    blocked user by that column, so no activity could name them without it.
    """
    user.ap_profile_id = f"{app.config['SERVER_URL']}/u/{user.user_name}".lower()
    db.session.commit()
    return user.ap_profile_id


def test_site_ban_by_a_non_admin_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, blocker = _seed_site_ban_blocker(grant_admin=False)
    victim = make_user(instance, 'victim')
    db.session.commit()

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=f'https://{instance.domain}')

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Does not have permission'


def test_site_ban_of_a_local_user_delegates_and_returns_without_remove_data(
        app, db_session, monkeypatch):
    """A remote admin's site ban of one of our users is recorded by `ban_user`, but must not delete their content here,
    even with `removeData` set.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, blocker = _seed_site_ban_blocker()
    victim = make_user(None, 'victim', local=True)
    victim_ap_profile_id = _stamp_local_ap_profile_id(app, victim)

    calls = record_moderation(monkeypatch, 'ban_user', 'site_ban_remove_data')

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim_ap_profile_id,
                              target=f'https://{instance.domain}', removeData=True)

    dispatch(activity)

    assert len(calls['ban_user']) == 1
    args, kwargs = calls['ban_user'][0]
    assert kwargs == {}
    blocker_arg, blocked_arg, community_arg, core_activity_arg = args
    assert sa_inspect(blocker_arg).identity[0] == blocker.id
    assert sa_inspect(blocked_arg).identity[0] == victim.id
    assert community_arg is None
    assert core_activity_arg is activity

    assert calls['site_ban_remove_data'] == []

    log = ActivityPubLog.query.one()
    assert log.result == 'Debug this'
    assert log.exception_message == 'Remote Admin in banning one of our users from their site'


def test_site_ban_of_a_local_user_reinvokes_ban_user_even_if_already_banned(
        app, db_session, monkeypatch):
    """The local-user branch does not check whether the user is already banned, unlike the branch for remote users.
    `ban_user` itself returns early on a repeat, so the user is not notified twice.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, blocker = _seed_site_ban_blocker()
    victim = make_user(None, 'victim', local=True)
    victim.banned = True
    victim_ap_profile_id = _stamp_local_ap_profile_id(app, victim)

    calls = record_moderation(monkeypatch, 'ban_user')

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim_ap_profile_id,
                              target=f'https://{instance.domain}')

    dispatch(activity)

    assert len(calls['ban_user']) == 1

    log = ActivityPubLog.query.one()
    assert log.result == 'Debug this'


def test_site_ban_of_a_user_on_a_different_instance_is_only_monitored(app, db_session, monkeypatch):
    """An admin's authority ends at their own instance, so nobody is banned here unless the auto-ban setting
    names the admin's instance.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, blocker = _seed_site_ban_blocker()
    other_instance = make_instance('victim-instance.example')
    victim = make_user(other_instance, 'victim')
    db.session.commit()

    calls = record_moderation(monkeypatch, 'ban_user', 'site_ban_remove_data')

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=f'https://{instance.domain}')

    dispatch(activity)

    assert calls['ban_user'] == []
    assert calls['site_ban_remove_data'] == []

    log = ActivityPubLog.query.one()
    assert log.result == 'Debug this'
    assert log.exception_message == 'Remote Admin is banning a user of a different instance from their site'


def _seed_ordinary_site_ban(instance_domain='peer.example', banned_baseline=False):
    """An instance, its admin and a remote user of the same instance: the only combination that reaches the ordinary
    site ban.
    """
    instance, blocker = _seed_site_ban_blocker(instance_domain)
    victim = make_user(instance, 'victim')
    victim.banned = banned_baseline
    db.session.commit()
    return instance, blocker, victim


def test_ordinary_site_ban_delegates_to_ban_user_like_the_local_branch_above(
        app, db_session, monkeypatch):
    """`ban_user` records the ban on an InstanceBan row but never sets `User.banned`, so the arm must do both."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, blocker, victim = _seed_ordinary_site_ban()
    victim_id = victim.id

    assert 'ban_until' not in sa_inspect(User).columns.keys()

    calls = record_moderation(monkeypatch, 'ban_user')

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=f'https://{instance.domain}',
                              expires='2099-03-04T05:06:07Z')

    dispatch(activity)

    assert len(calls['ban_user']) == 1
    args, kwargs = calls['ban_user'][0]
    assert kwargs == {}
    blocker_arg, blocked_arg, community_arg, core_activity_arg = args
    assert sa_inspect(blocker_arg).identity[0] == blocker.id
    assert sa_inspect(blocked_arg).identity[0] == victim_id
    assert community_arg is None
    assert core_activity_arg is activity

    db.session.expire_all()
    fresh = db.session.get(User, victim_id)
    assert fresh.banned is True

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_ordinary_site_ban_records_the_expiry_end_to_end(app, db_session, monkeypatch):
    """Runs the real `ban_user`, so the peer's `expires` must reach a stored column. If it were lost, a temporary ban
    would become permanent.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, blocker, victim = _seed_ordinary_site_ban()
    victim_id = victim.id
    assert db.session.query(InstanceBan).count() == 0

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=f'https://{instance.domain}',
                              expires='2099-03-04T05:06:07Z')

    dispatch(activity)

    db.session.expire_all()
    ban = db.session.query(InstanceBan).filter_by(user_id=victim_id).one()
    recorded = ban.banned_until
    assert recorded is not None
    if recorded.tzinfo is not None:
        recorded = recorded.astimezone(timezone.utc).replace(tzinfo=None)
    assert recorded == datetime(2099, 3, 4, 5, 6, 7)

    assert db.session.get(User, victim_id).banned is True
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_ordinary_site_ban_records_endTime_when_expires_is_absent(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, blocker, victim = _seed_ordinary_site_ban()
    victim_id = victim.id

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=f'https://{instance.domain}',
                              endTime='2088-11-12T13:14:15Z')

    dispatch(activity)

    db.session.expire_all()
    ban = db.session.query(InstanceBan).filter_by(user_id=victim_id).one()
    recorded = ban.banned_until
    assert recorded is not None
    if recorded.tzinfo is not None:
        recorded = recorded.astimezone(timezone.utc).replace(tzinfo=None)
    assert recorded == datetime(2088, 11, 12, 13, 14, 15)

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_ordinary_site_ban_survives_an_unparseable_expiry_as_a_permanent_ban(
        app, db_session, monkeypatch):
    """An expiry that cannot be parsed counts as none. Raising would roll the whole ban back."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, blocker, victim = _seed_ordinary_site_ban()
    victim_id = victim.id

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=f'https://{instance.domain}',
                              expires='not-a-real-date')

    dispatch(activity)

    db.session.expire_all()
    assert db.session.get(User, victim_id).banned is True
    ban = db.session.query(InstanceBan).filter_by(user_id=victim_id).one()
    assert ban.banned_until is None

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_ordinary_site_ban_calls_remove_data_when_removeData_is_set(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, blocker, victim = _seed_ordinary_site_ban()

    calls = record_moderation(monkeypatch, 'ban_user', 'site_ban_remove_data')

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=f'https://{instance.domain}', removeData=True)

    dispatch(activity)

    assert len(calls['site_ban_remove_data']) == 1
    args, kwargs = calls['site_ban_remove_data'][0]
    assert kwargs == {}
    blocker_id_arg, blocked_arg = args
    assert blocker_id_arg == blocker.id
    assert sa_inspect(blocked_arg).identity[0] == victim.id

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_ordinary_site_ban_skips_remove_data_when_removeData_is_absent(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, blocker, victim = _seed_ordinary_site_ban()

    calls = record_moderation(monkeypatch, 'ban_user', 'site_ban_remove_data')

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=f'https://{instance.domain}')

    dispatch(activity)

    assert calls['site_ban_remove_data'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_site_ban_already_banned_skips_rebanning_but_still_succeeds(app, db_session, monkeypatch):
    """A remote temporary ban must not replace our own permanent one, so the expiry in the activity is ignored for a
    user who is already banned. Their content is still removed when asked.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, blocker, victim = _seed_ordinary_site_ban(banned_baseline=True)
    baseline_until = utcnow()
    victim.banned_until = baseline_until
    db.session.commit()
    victim_id = victim.id

    calls = record_moderation(monkeypatch, 'site_ban_remove_data')

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=f'https://{instance.domain}',
                              expires='2099-01-01T00:00:00Z', removeData=True)

    dispatch(activity)

    db.session.expire_all()
    fresh = db.session.get(User, victim_id)
    assert fresh.banned is True
    assert fresh.banned_until == baseline_until
    assert db.session.query(InstanceBan).count() == 0

    assert len(calls['site_ban_remove_data']) == 1

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def _seed_bannable_community(host='peer.example', name='microblogs'):
    """A community that can be looked up without a refresh over HTTP. Each test seeds its own blocker and victim."""
    seed_community_owner(host)  # instance id 1 + local owner user id 1
    community = make_community(name, host=host)
    community.ap_fetched_at = utcnow()
    db.session.commit()
    return community


def _seed_community_ban_blocker(domain='blocker.example', name='blockermod'):
    instance = make_instance(domain)
    blocker = make_user(instance, name)
    blocker.ap_fetched_at = utcnow()
    db.session.commit()
    return blocker


def _seed_community_ban_victim(domain='victim.example'):
    instance = make_instance(domain)
    victim = make_user(instance, 'victim')
    db.session.commit()
    return victim


def test_community_ban_of_an_unfound_community_is_ignored(app, db_session, monkeypatch):
    """The lookup does not create or fetch the community, so an unknown `target` costs no HTTP request."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    blocker = _seed_community_ban_blocker()
    victim = _seed_community_ban_victim()

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target='https://peer.example/c/does-not-exist')

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Blocked or unfound community'


def test_community_ban_neither_moderator_nor_instance_admin_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community = _seed_bannable_community()
    blocker = _seed_community_ban_blocker()
    victim = _seed_community_ban_victim()

    calls = record_moderation(monkeypatch, 'ban_user', 'community_ban_remove_data')

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=community.ap_profile_id)

    dispatch(activity)

    assert calls['ban_user'] == []
    assert calls['community_ban_remove_data'] == []

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Does not have permission'


def test_community_ban_by_a_moderator_who_is_not_an_instance_admin_succeeds(app, db_session, monkeypatch):
    """Either role is enough. This blocker has only the first, and the next test's only the second."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community = _seed_bannable_community()
    blocker = _seed_community_ban_blocker()
    victim = _seed_community_ban_victim()
    make_community_member(blocker, community, is_moderator=True)
    assert community.is_moderator(blocker) is True
    assert community.is_instance_admin(blocker) is False

    calls = record_moderation(monkeypatch, 'ban_user')

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=community.ap_profile_id)

    dispatch(activity)

    assert len(calls['ban_user']) == 1
    args, kwargs = calls['ban_user'][0]
    blocker_arg, blocked_arg, community_arg, core_activity_arg = args
    assert sa_inspect(blocker_arg).identity[0] == blocker.id
    assert sa_inspect(blocked_arg).identity[0] == victim.id
    assert sa_inspect(community_arg).identity[0] == community.id
    assert core_activity_arg is activity

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_community_ban_by_an_instance_admin_who_is_not_a_moderator_succeeds(app, db_session, monkeypatch):
    """The role is on the community's home instance, not on the blocker's own. Also covers `removeData` for a community
    ban.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community = _seed_bannable_community()
    blocker = _seed_community_ban_blocker()
    victim = _seed_community_ban_victim()
    db.session.add(InstanceRole(instance_id=community.instance_id, user_id=blocker.id, role='admin'))
    db.session.commit()
    assert community.is_instance_admin(blocker) is True
    assert community.is_moderator(blocker) is False

    calls = record_moderation(monkeypatch, 'ban_user', 'community_ban_remove_data')

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=community.ap_profile_id, removeData=True)

    dispatch(activity)

    assert len(calls['ban_user']) == 1
    assert len(calls['community_ban_remove_data']) == 1
    rd_args, rd_kwargs = calls['community_ban_remove_data'][0]
    blocker_id_arg, community_id_arg, blocked_arg = rd_args
    assert blocker_id_arg == blocker.id
    assert community_id_arg == community.id
    assert sa_inspect(blocked_arg).identity[0] == victim.id

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_community_ban_skips_remove_data_when_removeData_is_absent(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community = _seed_bannable_community()
    blocker = _seed_community_ban_blocker()
    victim = _seed_community_ban_victim()
    make_community_member(blocker, community, is_moderator=True)

    calls = record_moderation(monkeypatch, 'ban_user', 'community_ban_remove_data')

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=community.ap_profile_id)
    assert 'removeData' not in activity

    dispatch(activity)

    assert calls['community_ban_remove_data'] == []
    assert len(calls['ban_user']) == 1

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_community_ban_already_banned_skips_ban_user_but_still_succeeds(app, db_session, monkeypatch):
    """Being banned already skips only the ban; the content is still removed."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community = _seed_bannable_community()
    blocker = _seed_community_ban_blocker()
    victim = _seed_community_ban_victim()
    victim.banned = True
    db.session.commit()
    make_community_member(blocker, community, is_moderator=True)

    calls = record_moderation(monkeypatch, 'ban_user', 'community_ban_remove_data')

    activity = inbox_activity(blocker, activity_type='Block',
                              object_uri=victim.ap_profile_id,
                              target=community.ap_profile_id, removeData=True)

    dispatch(activity)

    assert calls['ban_user'] == []
    assert len(calls['community_ban_remove_data']) == 1

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_community_ban_when_announced_short_circuits_target_resolution(app, db_session, monkeypatch):
    """For an announced Block the community is the one that announced it, so `target` is not looked up: here it names a
    community that does not exist, and the ban still succeeds. The permission check is made against the inner Block's
    actor.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community = _seed_bannable_community(host='announcer.example')
    blocker = _seed_community_ban_blocker()
    blocker.ap_fetched_at = utcnow()
    victim = _seed_community_ban_victim()
    make_community_member(blocker, community, is_moderator=True)
    db.session.commit()

    calls = record_moderation(monkeypatch, 'ban_user')

    inner_block = {
        'id': f'https://blocker.example/activities/block-{victim.id}',  # an activity's id must be on its actor's host
        'type': 'Block',
        'actor': blocker.ap_profile_id,
        'object': victim.ap_profile_id,
        'target': 'https://announcer.example/c/this-community-does-not-exist',
    }
    activity = inbox_activity(community, activity_type='Announce', object=inner_block)

    dispatch(activity)

    assert len(calls['ban_user']) == 1
    args, kwargs = calls['ban_user'][0]
    blocker_arg, blocked_arg, community_arg, core_activity_arg = args
    assert sa_inspect(community_arg).identity[0] == community.id
    assert core_activity_arg is inner_block


def test_mastodon_no_target_creates_a_block_and_logs_success(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    blocker = make_user(instance, 'blocker')
    blocker.ap_fetched_at = utcnow()
    victim = make_user(instance, 'victim')
    db.session.commit()

    activity = inbox_activity(blocker, activity_type='Block', object_uri=victim.ap_profile_id)
    assert 'target' not in activity

    dispatch(activity)

    UserBlock.query.filter_by(blocker_id=blocker.id, blocked_id=victim.id).one()

    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.activity_type == 'User Block'


def test_mastodon_no_target_skips_a_duplicate_and_logs_ignored(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    blocker = make_user(instance, 'blocker')
    blocker.ap_fetched_at = utcnow()
    victim = make_user(instance, 'victim')
    db.session.commit()
    make_user_block(blocker, victim)

    activity = inbox_activity(blocker, activity_type='Block', object_uri=victim.ap_profile_id)

    dispatch(activity)

    assert UserBlock.query.filter_by(blocker_id=blocker.id, blocked_id=victim.id).count() == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Already blocked'
    assert log.activity_type == 'User Block'


def _mastodon_undo_block(blocker, blocked_ap_id):
    return inbox_activity(blocker, activity_type='Undo', object={
        'id': f'{blocker.ap_profile_id}#blocks/1', 'type': 'Block', 'actor': blocker.ap_profile_id,
        'object': blocked_ap_id})


@pytest.mark.parametrize('blocked_before', [True, False])
def test_mastodon_undo_of_a_block_with_no_target_lifts_the_person_block(app, db_session, monkeypatch, blocked_before):
    """Mastodon's Undo of a person's Block names no target either, so it must not be read as the Undo of a ban."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    blocker = make_user(instance, 'blocker')
    blocker.ap_fetched_at = utcnow()
    victim = make_user(instance, 'victim')
    db.session.commit()
    if blocked_before:
        make_user_block(blocker, victim)

    dispatch(_mastodon_undo_block(blocker, victim.ap_profile_id))

    assert UserBlock.query.filter_by(blocker_id=blocker.id, blocked_id=victim.id).count() == 0
    log = ActivityPubLog.query.one()
    assert (log.activity_type, log.result, log.exception_message) == (
        ('User Block', 'success', None) if blocked_before else ('User Block', 'ignored', 'Not blocked'))


@pytest.mark.parametrize('blocked', [{'type': 'Person'}, ['https://peer.example/u/victim'], None])
def test_an_undo_of_a_block_whose_object_is_not_an_actor_id_is_refused(app, db_session, monkeypatch, blocked):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    blocker = make_user(make_instance('peer.example'), 'blocker')
    blocker.ap_fetched_at = utcnow()
    db.session.commit()

    dispatch(_mastodon_undo_block(blocker, blocked))

    log = ActivityPubLog.query.one()
    assert (log.result, log.exception_message) == ('failure', 'Block object is not an actor ID')


def test_an_undo_of_a_block_with_an_embedded_object_lifts_the_block(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    blocker = make_user(instance, 'blocker')
    blocker.ap_fetched_at = utcnow()
    victim = make_user(instance, 'victim')
    db.session.commit()
    make_user_block(blocker, victim)

    dispatch(_mastodon_undo_block(blocker, {'id': victim.ap_profile_id, 'type': 'Person'}))

    assert UserBlock.query.filter_by(blocker_id=blocker.id, blocked_id=victim.id).count() == 0
    log = ActivityPubLog.query.one()
    assert (log.activity_type, log.result) == ('User Block', 'success')
