"""sync_discovery does not fetch an entry again within UNRESOLVED_RETRY_DAYS of finding it does not resolve.

A directory entry whose actor does not resolve to a community was fetched again every night, twice (the canonical-id
pre-check and find_actor_or_create), because a failed add does not count against the per-run caps. Now the failure is
stamped on the entry (`unresolved_at`) and the entry is skipped until 7 days have passed (the Owner's choice of
2026-12-18); one that then resolves loses the stamp. An entry whose pre-check fetch fails is not fetched a second time.
After the rest an entry is tried only on its own night (id mod 7 = day number mod 7), so the entries found dead on one
night come due over a week, not together: each rests 7 to 13 days (the Owner's choice of 2026-12-19).
"""
from datetime import datetime, timedelta

import pytest

from app import db
from app.discovery import UNRESOLVED_RETRY_DAYS, UNRESOLVED_RETRY_SLOTS, sync
from app.discovery.sync import reconcile_sync
from app.models import utcnow
from app.tables.discovery import DiscoveryEntry, DiscoverySync
from app.utils import set_setting
from tests.discovery_fixtures import add_entry, fresh_cache  # noqa: F401
from tests.factories import make_instance, make_user
from tests import test_discovery_sync_reconcile

fed = test_discovery_sync_reconcile.fed   # the same doubles for everything that leaves this process

pytestmark = pytest.mark.usefixtures('site', 'fresh_cache')


@pytest.fixture(autouse=True)
def founder(db_session):
    make_user(make_instance('test.piefed.local', software='piefed'), 'founder', local=True)
    set_setting('discovery_sync_per_host', 2)


def _unresolvable(monkeypatch, fed):
    def nothing(url, community_only=False):
        fed['resolve'].append(url)
        return None
    monkeypatch.setattr(sync, 'find_actor_or_create', nothing)


def _night_of(entry_id, weeks=0):
    """A run time on the entry's own night (its retry slot), `weeks` weeks on from a fixed day."""
    base = datetime(2026, 12, 21, 2, 5)
    return base + timedelta(days=(entry_id - base.toordinal()) % UNRESOLVED_RETRY_SLOTS + 7 * weeks)


def _run_at(monkeypatch, when):
    monkeypatch.setattr(sync, 'utcnow', lambda: when)


def _stamp(entry_id):
    db.session.expire_all()
    return db.session.get(DiscoveryEntry, entry_id).unresolved_at


def test_the_window_is_seven_days():
    assert UNRESOLVED_RETRY_DAYS == 7


def test_an_entry_that_does_not_resolve_is_stamped_and_not_fetched_the_next_night(db_session, fed, monkeypatch):
    entry = add_entry('Gone', host='tube.example')
    entry_id = entry.id
    _unresolvable(monkeypatch, fed)

    before = utcnow()
    reconcile_sync()

    assert fed['resolve'] == [entry.actor_url]
    assert _stamp(entry_id) >= before
    fed['resolve'].clear()

    reconcile_sync()

    assert fed['resolve'] == []


def test_after_the_window_it_is_tried_again_on_its_night(db_session, fed, monkeypatch):
    entry = add_entry('Gone', host='tube.example')
    night = _night_of(entry.id, weeks=1)
    entry.unresolved_at = night - timedelta(days=UNRESOLVED_RETRY_DAYS, minutes=1)
    db.session.commit()
    _unresolvable(monkeypatch, fed)
    _run_at(monkeypatch, night)

    reconcile_sync()

    assert fed['resolve'] == [entry.actor_url]
    assert _stamp(entry.id) == night   # stamped again


def test_after_the_window_it_waits_for_its_night(db_session, fed, monkeypatch):
    entry = add_entry('Gone', host='tube.example')
    night = _night_of(entry.id, weeks=2)
    entry.unresolved_at = night - timedelta(days=13)   # the longest rest: due the night after it was found dead
    db.session.commit()
    _unresolvable(monkeypatch, fed)

    for days_before in range(6, 0, -1):   # six nights past the window, none of them its own
        _run_at(monkeypatch, night - timedelta(days=days_before))
        reconcile_sync()
    assert fed['resolve'] == []

    _run_at(monkeypatch, night)
    reconcile_sync()
    assert fed['resolve'] == [entry.actor_url]


def test_just_inside_the_window_it_is_left_alone_even_on_its_night(db_session, fed, monkeypatch):
    entry = add_entry('Gone', host='tube.example')
    night = _night_of(entry.id, weeks=1)
    entry.unresolved_at = night - timedelta(days=UNRESOLVED_RETRY_DAYS) + timedelta(minutes=1)
    db.session.commit()
    _unresolvable(monkeypatch, fed)
    _run_at(monkeypatch, night)

    reconcile_sync()

    assert fed['resolve'] == []


def test_entries_found_dead_together_come_due_over_a_week(db_session, fed, monkeypatch):
    set_setting('discovery_sync_per_host', 1)
    found = datetime(2026, 12, 21, 2, 5)
    entries = [add_entry(f'Gone{i}', host=f'tube{i}.example') for i in range(2 * UNRESOLVED_RETRY_SLOTS)]
    for entry in entries:
        entry.unresolved_at = found
    db.session.commit()
    _unresolvable(monkeypatch, fed)

    tried_per_night = []
    for night in range(1, 15):
        _run_at(monkeypatch, found + timedelta(days=night))
        fed['resolve'].clear()
        reconcile_sync()
        tried_per_night.append(len(fed['resolve']))

    assert tried_per_night[:6] == [0] * 6   # still resting
    assert tried_per_night[6:13] == [2] * 7   # nights 7 to 13: two a night, every entry once
    assert tried_per_night[13] == 2   # night 14: night 7's pair again, a week after they were stamped again


def test_one_that_resolves_after_the_window_loses_its_stamp_and_is_synced(db_session, fed, monkeypatch):
    entry = add_entry('Back', host='tube.example')
    night = _night_of(entry.id, weeks=1)
    entry.unresolved_at = night - timedelta(days=UNRESOLVED_RETRY_DAYS + 1)
    db.session.commit()
    entry_id = entry.id
    _run_at(monkeypatch, night)

    assert reconcile_sync()['added'] == 1

    assert _stamp(entry_id) is None
    assert DiscoverySync.query.filter_by(entry_id=entry_id).count() == 1


def test_a_skipped_entry_leaves_the_rest_of_its_host_alone(db_session, fed, monkeypatch):
    gone = add_entry('Gone', host='tube.example', followers=10)
    gone.unresolved_at = utcnow()
    db.session.commit()
    fine = add_entry('Fine', host='tube.example', followers=5)

    summary = reconcile_sync()

    assert summary['added'] == 1
    assert fed['resolve'] == [fine.actor_url]


@pytest.mark.parametrize('answer', [None, ['not', 'an', 'object']])
def test_an_entry_that_cannot_be_fetched_is_stamped_without_a_second_fetch(db_session, fed, monkeypatch, caplog,
                                                                           answer):
    """The pre-check fetch already GETs the URL the way find_actor_or_create would (unsigned, signed on a 401, no
    redirects), so a dead entry costs one fetch, not two."""
    entry = add_entry('Dead', host='tube.example')
    entry_id, actor_url = entry.id, entry.actor_url
    fetched = []
    monkeypatch.setattr(sync, 'remote_object_to_json', lambda url: fetched.append(url) or answer)
    _unresolvable(monkeypatch, fed)
    caplog.set_level('INFO')

    before = utcnow()
    summary = reconcile_sync()

    assert summary['added'] == 0
    assert fetched == [actor_url]
    assert fed['resolve'] == []
    assert _stamp(entry_id) >= before
    assert f'discovery sync: {actor_url} could not be fetched' in caplog.text


def test_a_fetched_entry_that_is_not_a_community_is_still_stamped_and_logged(db_session, fed, monkeypatch, caplog):
    entry = add_entry('Person', host='tube.example')
    _unresolvable(monkeypatch, fed)
    caplog.set_level('INFO')

    reconcile_sync()

    assert fed['resolve'] == [entry.actor_url]
    assert f'discovery sync: {entry.actor_url} did not resolve to a community' in caplog.text
