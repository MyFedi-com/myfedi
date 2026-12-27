"""The daily poll of one synced community."""
import pytest

from app import db
from app.discovery import sync
from app.discovery.sync import poll_synced_community
from app.models import utcnow
from app.tables.discovery import DiscoverySync
from tests.factories import make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture(autouse=True)
def founder(db_session):
    """Takes user id 1, which counts as an admin whatever its roles."""
    make_user(make_instance('test.piefed.local', software='piefed'), 'founder', local=True)


@pytest.fixture
def row(db_session):
    """A sync row whose last poll failed, so a test can see the error cleared."""
    community = make_community('zqchan', host='tube.example')
    row = DiscoverySync(community_id=community.id, follow_target=community.ap_profile_id, last_error='old')
    db.session.add(row)
    db.session.commit()
    return row


def stub(monkeypatch, outcome=None, raises=None):
    """Replace run_backfill with one that gives `outcome` or raises; returns its calls."""
    calls = []

    def run(community_id, stop_at_known=False):
        calls.append((community_id, stop_at_known))
        if raises:
            raise raises
        return outcome
    monkeypatch.setattr(sync, 'run_backfill', run)
    return calls


def test_a_good_poll_stops_at_known_posts_records_the_time_and_clears_the_error(row, monkeypatch):
    calls = stub(monkeypatch)

    poll_synced_community(row.community_id)

    fresh = db.session.get(DiscoverySync, row.community_id)
    assert calls == [(row.community_id, True)]
    assert fresh.last_polled_at is not None and fresh.last_error is None


def test_an_unreadable_outbox_is_recorded(row, monkeypatch):
    stub(monkeypatch, outcome='outbox unreadable')
    poll_synced_community(row.community_id)
    assert db.session.get(DiscoverySync, row.community_id).last_error == 'outbox unreadable'


def test_an_exception_is_recorded_truncated_and_not_raised(row, monkeypatch):
    stub(monkeypatch, raises=RuntimeError('x' * 400))
    poll_synced_community(row.community_id)
    error = db.session.get(DiscoverySync, row.community_id).last_error
    assert error.startswith('RuntimeError: x') and len(error) == 255


def test_a_missing_row_does_nothing(db_session, monkeypatch):
    calls = stub(monkeypatch)
    poll_synced_community(999999)
    assert calls == []


@pytest.mark.parametrize('change', ['banned', 'deleted'])
def test_a_banned_or_deleted_community_loses_its_row_unpolled(row, monkeypatch, change):
    calls = stub(monkeypatch)
    community = db.session.get(sync.Community, row.community_id)
    if change == 'banned':
        community.banned = True
    else:
        community.ap_deleted_at = utcnow()
    db.session.commit()

    poll_synced_community(row.community_id)

    assert calls == [] and db.session.get(DiscoverySync, row.community_id) is None


def test_a_row_dropped_mid_poll_ends_quietly(row, monkeypatch):
    community_id = row.community_id

    def run(cid, stop_at_known=False):
        db.session.delete(db.session.get(DiscoverySync, cid))   # a concurrent reconcile drops the row
        db.session.commit()
        return None
    monkeypatch.setattr(sync, 'run_backfill', run)

    poll_synced_community(community_id)

    assert db.session.get(DiscoverySync, community_id) is None


def test_an_unusable_community_gets_its_peer_an_undo(row, monkeypatch):
    undone = []
    monkeypatch.setattr(sync, 'send_instance_undo', lambda r, community: undone.append(r.community_id))
    stub(monkeypatch)
    db.session.get(sync.Community, row.community_id).banned = True
    db.session.commit()

    poll_synced_community(row.community_id)

    assert undone == [row.community_id] and db.session.get(DiscoverySync, row.community_id) is None
