"""The auto-ban (/admin/users/auto_ban) in the inbox's Block and Undo(Block), app/activitypub/routes.py.

A remote admin's site ban of an account on ANOTHER instance is only monitored, unless that admin's instance is listed in
`auto_ban_instances` and the reason names one of `auto_ban_instances_keywords`, when there are any. An auto-ban leaves
an InstanceBan marker for the banning instance, so that an Undo(Block) from that instance reverses it, and one
from a third instance does not.
"""
from datetime import datetime, timezone

import pytest

from app import db
from app.models import ActivityPubLog, InstanceBan, InstanceRole, ModLog, User, utcnow
from app.utils import set_setting
from tests.factories import inbox_activity, make_instance, make_user
from tests.test_inbox_dispatch_lock_delete import record_moderation
from tests.test_inbox_dispatch_preamble import dispatch


@pytest.fixture
def world(app, db_session, monkeypatch):
    """An admin of `trusted`, and a `victim` on a third instance."""
    from types import SimpleNamespace
    from tests.factories import make_site
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    make_instance('test.piefed.local', software='piefed')
    trusted = make_instance('trusted.example')
    admin = make_user(trusted, 'admin')
    admin.ap_fetched_at = utcnow()
    db.session.add(InstanceRole(instance_id=trusted.id, user_id=admin.id, role='admin'))
    elsewhere = make_instance('elsewhere.example')
    victim = make_user(elsewhere, 'victim')
    victim.ap_fetched_at = utcnow()
    db.session.commit()
    return SimpleNamespace(trusted=trusted, admin=admin, elsewhere=elsewhere, victim=victim)


def trust(world, keywords=''):
    """List the admin's instance for auto-bans, for reasons with these keywords or for any."""
    set_setting('auto_ban_instances', [world.trusted.id])
    set_setting('auto_ban_instances_keywords', keywords)
    db.session.commit()


def site_ban(world, target=None, **fields):
    return inbox_activity(world.admin, activity_type='Block', object_uri=world.victim.ap_profile_id,
                          target=target or f'https://{world.trusted.domain}', **fields)


def victim_row(world):
    db.session.expire_all()
    return db.session.get(User, world.victim.id)


def last_log():
    return ActivityPubLog.query.order_by(ActivityPubLog.id.desc()).first()


def test_a_ban_from_an_untrusted_instance_is_only_monitored(world):
    dispatch(site_ban(world, summary='spam'))
    assert victim_row(world).banned is False
    assert InstanceBan.query.count() == 0
    assert last_log().exception_message == 'Remote Admin is banning a user of a different instance from their site'


def test_a_trusted_instances_ban_is_applied_and_marked(world):
    trust(world)
    dispatch(site_ban(world, summary='spam'))
    assert victim_row(world).banned is True
    (marker,) = InstanceBan.query.filter_by(user_id=world.victim.id).all()
    assert marker.instance_id == world.trusted.id
    assert last_log().result == 'success'


@pytest.mark.parametrize('summary, applied', [('Posting SPAM links', True), ('being rude', False)])
def test_with_keywords_only_a_ban_whose_reason_names_one_is_applied(world, summary, applied):
    trust(world, keywords='\nspam\nscam\n')
    dispatch(site_ban(world, summary=summary))
    assert victim_row(world).banned is applied
    assert (InstanceBan.query.count() == 1) is applied


def test_a_ban_with_no_reason_never_matches_a_keyword(world):
    trust(world, keywords='spam')
    dispatch(site_ban(world))
    assert victim_row(world).banned is False


def test_an_account_banned_already_gets_no_marker(world):
    trust(world)
    world.victim.banned = True
    db.session.commit()
    dispatch(site_ban(world, summary='spam'))
    assert InstanceBan.query.count() == 0


# ban_user records the ban for the instance the activity's target names, which a peer may make another one. The marker
# is then a row of its own.

@pytest.mark.parametrize('fields, until', [
    ({'expires': '2031-01-02T03:04:05Z'}, datetime(2031, 1, 2, 3, 4, 5, tzinfo=timezone.utc)),
    ({'endTime': '2031-01-02T03:04:05Z'}, datetime(2031, 1, 2, 3, 4, 5, tzinfo=timezone.utc)),
    ({}, None),
    ({'expires': 'not a date at all'}, None),  # unparseable: permanent, as ban_user reads it
    ({'expires': '2001-01-01T00:00:00Z'}, None),  # already passed: permanent, as ban_user reads it
], ids=['expires', 'endTime', 'none', 'unparseable', 'passed'])
def test_the_marker_carries_the_bans_expiry_as_ban_user_reads_it(world, fields, until):
    trust(world)
    dispatch(site_ban(world, target=f'https://{world.elsewhere.domain}', summary='spam', **fields))
    assert victim_row(world).banned is True
    marker = InstanceBan.query.filter_by(user_id=world.victim.id, instance_id=world.trusted.id).one()
    stored = marker.banned_until
    if stored is not None and stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    assert stored == until
    assert last_log().result == 'success'


def test_an_existing_marker_is_left_alone(world, monkeypatch):
    trust(world)
    calls = record_moderation(monkeypatch, 'ban_user')
    db.session.add(InstanceBan(user_id=world.victim.id, instance_id=world.trusted.id))
    db.session.commit()
    dispatch(site_ban(world, summary='spam'))
    assert len(calls['ban_user']) == 1
    assert InstanceBan.query.count() == 1


def undo(world, actor=None):
    """An Undo of the victim's ban, by `actor` or by the admin who made it."""
    actor = actor or world.admin
    block = {'type': 'Block', 'actor': actor.ap_profile_id, 'object': world.victim.ap_profile_id,
             'target': f'https://{actor.instance.domain}', 'summary': 'appeal granted'}
    return inbox_activity(actor, activity_type='Undo', object_uri=None, object=block)


def test_the_banning_instances_undo_reverses_its_auto_ban(world):
    trust(world)
    dispatch(site_ban(world, summary='spam'))
    dispatch(undo(world))
    victim = victim_row(world)
    assert (victim.banned, victim.banned_until) == (False, None)
    assert InstanceBan.query.filter_by(user_id=world.victim.id, instance_id=world.trusted.id).count() == 0
    assert last_log().exception_message == 'Auto-ban reversed by the instance that issued the ban'
    assert ModLog.query.filter_by(action='unban_user').count() == 1


def test_an_undo_without_a_summary_reverses_it_too(world, monkeypatch):
    calls = record_moderation(monkeypatch, 'add_to_modlog')
    db.session.add(InstanceBan(user_id=world.victim.id, instance_id=world.trusted.id, auto_ban=True))
    world.victim.banned = True
    db.session.commit()
    activity = undo(world)
    del activity['object']['summary']
    dispatch(activity)
    assert victim_row(world).banned is False
    ((args, kwargs),) = calls['add_to_modlog']
    assert kwargs['reason'] == ''
