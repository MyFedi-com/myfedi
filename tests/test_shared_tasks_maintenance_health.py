"""The scheduled tasks that watch other instances: `sync_defederation_subscriptions`, `check_instance_health` and the
nodeinfo half of `monitor_healthy_instances`. The other half, admin roles and emoji, is in
`test_shared_tasks_maintenance_identity.py`.

No request reaches a transport: the tests replace the fetch helpers, mostly in the task's own module, and most hand
back real `httpx.Response` objects. A test that forgets to do so does not fail, because `get_request_instance` turns
every error into a 500 answer and the test then takes the failure path.

`monitor_healthy_instances` counts an unusable discovery answer as one failure and the nodeinfo address that is still
missing as another. The expected `failures` follow from that.

The tasks have a database connection of their own, so rows must be committed before a task runs, and are read again
afterwards.
"""

from datetime import timedelta

import httpx
import pytest
from sqlalchemy.orm import Session

from app import db
from app.models import BannedInstances, DefederationSubscription, Instance, utcnow
from app.shared.tasks.maintenance import (
    _version_at_least,
    check_instance_health,
    monitor_healthy_instances,
    sync_defederation_subscriptions,
)
from tests.factories import make_instance


class _Recorder:
    """Replacement for a function that remembers its calls as `(args, kwargs)` pairs in `calls` and returns `result`."""

    def __init__(self, result=None):
        self.calls = []
        self.result = result

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


def _response(status_code=200, payload=None):
    """A real `httpx.Response`, because the tasks parse and close it."""
    if payload is None:
        return httpx.Response(status_code=status_code)
    return httpx.Response(status_code=status_code, json=payload)


NODEINFO_LINK = 'http://nodeinfo.diaspora.software/ns/schema/2.0'


def _seed_instance(domain, software='mastodon'):
    """Create an instance that the tasks will look at.

    They skip the instances we host, and in an empty database id 1 counts as ours. So a dormant, gone instance, which
    the tasks ignore, is created first to take that id.
    """
    if db.session.query(Instance).filter_by(domain='reserved-id-one.example').first() is None:
        reserved = Instance(domain='reserved-id-one.example', software='mastodon')
        reserved.dormant = True
        reserved.gone_forever = True
        reserved.start_trying_again = utcnow() + timedelta(days=365)
        db.session.add(reserved)
        db.session.commit()
    return make_instance(domain, software=software)


class TestSyncDefederationSubscriptions:
    """Each subscription is handed to `download_defeds`, which replaces that subscription's bans in one transaction."""

    def test_the_sync_itself_deletes_no_bans(self, db_session, monkeypatch):
        """Bans deleted before the download would leave those instances unbanned until it lands, or for good if it
        fails.
        """
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.download_defeds', _Recorder())
        sub = DefederationSubscription(domain='sub.example')
        db.session.add(sub)
        db.session.commit()
        db.session.add(BannedInstances(domain='from-sub.example', subscription_id=sub.id))
        db.session.add(BannedInstances(domain='from-admin.example', subscription_id=None))
        db.session.commit()

        sync_defederation_subscriptions()

        db.session.expire_all()
        remaining = {b.domain for b in db.session.query(BannedInstances).all()}
        assert remaining == {'from-sub.example', 'from-admin.example'}

    def test_every_subscription_is_handed_over_with_its_id_and_domain(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.download_defeds', recorder)
        first = DefederationSubscription(domain='one.example')
        second = DefederationSubscription(domain='two.example')
        db.session.add_all([first, second])
        db.session.commit()
        expected = {(first.id, 'one.example'), (second.id, 'two.example')}

        sync_defederation_subscriptions()

        assert {(c[0][0], c[0][1]) for c in recorder.calls} == expected
        assert all(c[1] == {'replace': True} for c in recorder.calls)

    def test_a_failing_download_rolls_back_and_re_raises(self, db_session, monkeypatch):
        """Celery must see the failure, and the existing ban must survive it."""
        def _boom(*args, **kwargs):
            raise RuntimeError('defed download failed')

        monkeypatch.setattr('app.shared.tasks.maintenance.download_defeds', _boom)
        sub = DefederationSubscription(domain='sub.example')
        db.session.add(sub)
        db.session.commit()
        db.session.add(BannedInstances(domain='from-sub.example', subscription_id=sub.id))
        db.session.commit()

        with pytest.raises(RuntimeError, match='defed download failed'):
            sync_defederation_subscriptions()

        db.session.expire_all()
        assert db.session.query(BannedInstances).filter_by(
            domain='from-sub.example').first() is not None

    def test_no_subscriptions_is_not_an_error(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.download_defeds', recorder)
        db.session.add(BannedInstances(domain='stale.example', subscription_id=None))
        db.session.commit()

        sync_defederation_subscriptions()

        db.session.expire_all()
        assert recorder.calls == []
        assert db.session.query(BannedInstances).filter_by(
            domain='stale.example').first() is not None


class TestMonitorHealthyInstances:
    """The nodeinfo half: discovery of an instance's nodeinfo address, the fetch from it, and the failure count that
    turns an instance dormant above 5 and gone for good above 12.
    """

    def test_the_failure_bookkeeping_survives_without_patch_db_session(self, db_session, monkeypatch):
        """`get_request_instance` counts the failure and commits through `db.session`, while the instance belongs to the
        task's own session. The count must still be stored. The three failures are the helper's, the bad answer's and
        the missing address's.
        """
        def _raise(*args, **kwargs):
            raise httpx.HTTPError('transport down')

        monkeypatch.setattr('app.utils.get_request', _raise)
        instance = _seed_instance('peer.example')
        instance.nodeinfo_href = None
        db.session.commit()
        instance_id = instance.id

        monitor_healthy_instances()

        db.session.expire_all()
        fresh = db.session.query(Instance).filter_by(id=instance_id).first()
        assert fresh.failures == 3
        assert fresh.dormant is False
        assert fresh.gone_forever is False

    def test_a_raising_helper_does_not_end_the_whole_sweep(self, db_session, monkeypatch):
        """One instance that cannot be asked must not end the run for the others."""
        def _raise(*args, **kwargs):
            raise RuntimeError('helper exploded')

        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance', _raise)
        for domain in ('one.example', 'two.example'):
            instance = _seed_instance(domain)
            instance.nodeinfo_href = None
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        touched = {i.domain for i in db.session.query(Instance).all() if i.failures > 0}
        assert touched == {'one.example', 'two.example'}

    def test_discovery_assigns_the_matching_href(self, db_session, monkeypatch):
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(200, {'links': [
                {'rel': NODEINFO_LINK, 'href': 'https://peer.example/nodeinfo/2.0'}]})))
        instance = _seed_instance('peer.example')
        instance.nodeinfo_href = None
        instance.failures = 3
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='peer.example').first()
        assert reloaded.nodeinfo_href == 'https://peer.example/nodeinfo/2.0'
        assert reloaded.failures == 0

    def test_a_non_dict_link_before_a_match_does_not_abort_discovery(self, db_session, monkeypatch):
        """A malformed entry must not hide the match after it. The text is exactly 'rel' because any other string would
        be skipped even without the type check.
        """
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(200, {'links': [
                'rel',
                {'rel': NODEINFO_LINK, 'href': 'https://odd.example/nodeinfo/2.0'},
            ]})))
        instance = _seed_instance('odd.example')
        instance.nodeinfo_href = None
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        assert db.session.query(Instance).filter_by(
            domain='odd.example').first().nodeinfo_href == 'https://odd.example/nodeinfo/2.0'

    def test_a_non_200_discovery_counts_a_failure(self, db_session, monkeypatch):
        """The count is exact because the missing address alone would already leave one failure."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(404)))
        instance = _seed_instance('missing.example')
        instance.nodeinfo_href = None
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        assert db.session.query(Instance).filter_by(
            domain='missing.example').first().failures == 2

    def test_a_genuine_3xx_discovery_response_counts_a_failure(self, db_session, monkeypatch):
        """A 304 is below 400, but it is not a usable answer either."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(304)))
        instance = _seed_instance('redirected.example')
        instance.nodeinfo_href = None
        instance.failures = 0
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        assert db.session.query(Instance).filter_by(
            domain='redirected.example').first().failures == 2

    def test_an_unmatched_document_counts_one_failure_not_one_per_link(self, db_session, monkeypatch):
        """Three unrelated links count as one failure for the document, not three. The second one is for the missing
        address.
        """
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(200, {'links': [
                {'rel': 'https://example.invalid/a', 'href': 'https://x.example/a'},
                {'rel': 'https://example.invalid/b', 'href': 'https://x.example/b'},
                {'rel': 'https://example.invalid/c', 'href': 'https://x.example/c'},
            ]})))
        instance = _seed_instance('noisy.example')
        instance.nodeinfo_href = None
        instance.failures = 0
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        assert db.session.query(Instance).filter_by(
            domain='noisy.example').first().failures == 2

    def test_a_lemmy_point_release_above_nine_is_rediscovered(self, db_session, monkeypatch):
        """Compared as text, '0.19.10' comes before '0.19.4', so an instance on a newer Lemmy would keep its old
        address. `get_request` is replaced because a Lemmy instance is asked for its admins too.
        """
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(200, {'links': [
                {'rel': NODEINFO_LINK, 'href': 'https://lemmy.example/nodeinfo/2.1'}]})))
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request', _Recorder(result=_response(404)))
        instance = _seed_instance('lemmy.example', software='lemmy')
        instance.version = '0.19.10'
        instance.nodeinfo_href = 'https://lemmy.example/nodeinfo/2.0.json'
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        assert db.session.query(Instance).filter_by(
            domain='lemmy.example').first().nodeinfo_href == 'https://lemmy.example/nodeinfo/2.1'

    def test_a_healthy_node_document_clears_the_failure_state(self, db_session, monkeypatch):
        """`get_request` is replaced because an instance that turns out to run PieFed is asked for its admins too."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(200, {'software': {'name': 'PieFed', 'version': '1.2.3'}})))
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request', _Recorder(result=_response(404)))
        instance = _seed_instance('healthy.example')
        instance.nodeinfo_href = 'https://healthy.example/nodeinfo/2.0'
        instance.failures = 4
        instance.start_trying_again = utcnow() - timedelta(days=30)   # left from an earlier dormancy
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='healthy.example').first()
        assert reloaded.software == 'piefed'
        assert reloaded.version == '1.2.3'
        assert reloaded.failures == 0
        assert reloaded.dormant is False
        assert reloaded.start_trying_again is None

    def test_a_non_200_node_response_drops_the_href_and_counts_a_failure(self, db_session, monkeypatch):
        """Without an address, the next run looks for it again."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(503)))
        instance = _seed_instance('flaky.example')
        instance.nodeinfo_href = 'https://flaky.example/nodeinfo/2.0'
        instance.failures = 0
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='flaky.example').first()
        assert reloaded.nodeinfo_href is None
        assert reloaded.failures == 1
        assert reloaded.most_recent_attempt is not None

    def test_a_genuine_3xx_node_response_drops_the_href_and_counts_a_failure(self, db_session, monkeypatch):
        """A 304 is below 400, but it is not a usable answer either."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(304)))
        instance = _seed_instance('redirected-node.example')
        instance.nodeinfo_href = 'https://redirected-node.example/nodeinfo/2.0'
        instance.failures = 0
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='redirected-node.example').first()
        assert reloaded.nodeinfo_href is None
        assert reloaded.failures == 1

    def test_the_sixth_failure_turns_an_instance_dormant(self, db_session, monkeypatch):
        """More than 5 failures are needed. The run adds the sixth."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(503)))
        instance = _seed_instance('sixth.example')
        instance.nodeinfo_href = 'https://sixth.example/nodeinfo/2.0'
        instance.failures = 5
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='sixth.example').first()
        assert reloaded.failures == 6
        assert reloaded.dormant is True
        assert reloaded.start_trying_again is not None

    def test_the_thirteenth_failure_in_the_3xx_node_arm_ends_gone_forever(self, db_session, monkeypatch):
        """More than 12 failures are needed. The run adds the thirteenth."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(503)))
        instance = _seed_instance('thirteenth.example')
        instance.nodeinfo_href = 'https://thirteenth.example/nodeinfo/2.0'
        instance.failures = 12
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='thirteenth.example').first()
        assert reloaded.failures == 13
        assert reloaded.gone_forever is True

    def test_the_fifth_failure_does_not(self, db_session, monkeypatch):
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(503)))
        instance = _seed_instance('fifth.example')
        instance.nodeinfo_href = 'https://fifth.example/nodeinfo/2.0'
        instance.failures = 4
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='fifth.example').first()
        assert reloaded.failures == 5
        assert reloaded.dormant is False

    def test_an_instance_with_no_href_after_discovery_escalates(self, db_session, monkeypatch):
        """An instance still without an address after discovery has threshold checks of its own."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(200, {'links': []})))
        instance = _seed_instance('nohref.example')
        instance.nodeinfo_href = None
        instance.failures = 12
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='nohref.example').first()
        assert reloaded.gone_forever is True

    def test_the_sixth_failure_in_the_no_href_else_arm_turns_dormant(self, db_session, monkeypatch):
        """The run adds two failures: one for the discovery answer and one for the missing address."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(404)))
        instance = _seed_instance('nohref-sixth.example')
        instance.nodeinfo_href = None
        instance.failures = 4
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='nohref-sixth.example').first()
        assert reloaded.failures == 6
        assert reloaded.dormant is True
        assert reloaded.start_trying_again is not None

    def test_the_fifth_failure_in_the_no_href_else_arm_does_not(self, db_session, monkeypatch):
        """The run adds two failures, for a total of five."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(404)))
        instance = _seed_instance('nohref-fifth.example')
        instance.nodeinfo_href = None
        instance.failures = 3
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='nohref-fifth.example').first()
        assert reloaded.failures == 5
        assert reloaded.dormant is False

    def test_the_thirteenth_failure_in_the_no_href_else_arm_ends_gone_forever(self, db_session, monkeypatch):
        """The run adds two failures, for a total of thirteen."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(404)))
        instance = _seed_instance('nohref-thirteenth.example')
        instance.nodeinfo_href = None
        instance.failures = 11
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='nohref-thirteenth.example').first()
        assert reloaded.failures == 13
        assert reloaded.gone_forever is True

    def test_the_twelfth_failure_in_the_no_href_else_arm_does_not_end_gone_forever(self, db_session, monkeypatch):
        """The run adds two failures, for a total of twelve."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(404)))
        instance = _seed_instance('nohref-twelfth.example')
        instance.nodeinfo_href = None
        instance.failures = 10
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='nohref-twelfth.example').first()
        assert reloaded.failures == 12
        assert reloaded.dormant is True
        assert reloaded.gone_forever is False

    def test_a_banned_domain_is_skipped_before_any_request(self, db_session, monkeypatch):
        recorder = _Recorder(result=_response(200, {'software': {'name': 'PieFed', 'version': '1.0'}}))
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance', recorder)
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.instance_banned', lambda domain: True)
        instance = _seed_instance('banned.example')
        instance.nodeinfo_href = 'https://banned.example/nodeinfo/2.0'
        db.session.commit()

        monitor_healthy_instances()

        assert recorder.calls == []

    def test_a_discovery_response_between_200_and_300_counts_no_failure_here(self, db_session, monkeypatch):
        """A 250 is neither a usable answer nor a failure, so only the missing address counts."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(250)))
        instance = _seed_instance('inbetween.example')
        instance.nodeinfo_href = None
        instance.failures = 0
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='inbetween.example').first()
        assert reloaded.failures == 1
        assert reloaded.nodeinfo_href is None

    def test_a_node_response_between_200_and_300_leaves_state_untouched(self, db_session, monkeypatch):
        """A 250 is neither a usable answer nor a failure."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(250)))
        instance = _seed_instance('node-inbetween.example')
        instance.nodeinfo_href = 'https://node-inbetween.example/nodeinfo/2.0'
        instance.failures = 3
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='node-inbetween.example').first()
        assert reloaded.failures == 3
        assert reloaded.nodeinfo_href == 'https://node-inbetween.example/nodeinfo/2.0'
        assert reloaded.software == 'mastodon'
        assert reloaded.version is None

    def test_a_raising_node_fetch_below_both_thresholds_counts_one_failure(self, db_session, monkeypatch):
        """A fetch that raises has threshold checks of its own."""
        def _raise(*args, **kwargs):
            raise RuntimeError('node fetch exploded')

        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance', _raise)
        instance = _seed_instance('excepting-below.example')
        instance.nodeinfo_href = 'https://excepting-below.example/nodeinfo/2.0'
        instance.failures = 4
        instance.most_recent_attempt = None
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='excepting-below.example').first()
        assert reloaded.failures == 5
        assert reloaded.dormant is False
        assert reloaded.gone_forever is False
        assert reloaded.most_recent_attempt is not None

    def test_the_sixth_failure_in_the_except_arm_turns_dormant(self, db_session, monkeypatch):
        def _raise(*args, **kwargs):
            raise RuntimeError('node fetch exploded')

        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance', _raise)
        instance = _seed_instance('excepting-sixth.example')
        instance.nodeinfo_href = 'https://excepting-sixth.example/nodeinfo/2.0'
        instance.failures = 5
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='excepting-sixth.example').first()
        assert reloaded.failures == 6
        assert reloaded.dormant is True
        assert reloaded.gone_forever is False
        assert reloaded.start_trying_again is not None

    def test_the_thirteenth_failure_in_the_except_arm_ends_gone_forever(self, db_session, monkeypatch):
        def _raise(*args, **kwargs):
            raise RuntimeError('node fetch exploded')

        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance', _raise)
        instance = _seed_instance('excepting-thirteenth.example')
        instance.nodeinfo_href = 'https://excepting-thirteenth.example/nodeinfo/2.0'
        instance.failures = 12
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='excepting-thirteenth.example').first()
        assert reloaded.failures == 13
        assert reloaded.dormant is True
        assert reloaded.gone_forever is True

    def test_the_twelfth_failure_in_the_except_arm_does_not_end_gone_forever(self, db_session, monkeypatch):
        def _raise(*args, **kwargs):
            raise RuntimeError('node fetch exploded')

        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance', _raise)
        instance = _seed_instance('excepting-twelfth.example')
        instance.nodeinfo_href = 'https://excepting-twelfth.example/nodeinfo/2.0'
        instance.failures = 11
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='excepting-twelfth.example').first()
        assert reloaded.failures == 12
        assert reloaded.dormant is True
        assert reloaded.gone_forever is False


class TestCheckInstanceHealthGoneForever:
    """An instance that has been dormant for more than five days past its retry date is marked gone for good."""

    def _dormant_since(self, domain, days_ago):
        """A dormant instance whose retry date was `days_ago` days ago."""
        instance = _seed_instance(domain)
        instance.dormant = True
        instance.gone_forever = False
        instance.start_trying_again = utcnow() - timedelta(days=days_ago)
        return instance

    def test_a_long_dormant_instance_is_marked_gone(self, db_session, monkeypatch):
        """Exactly five days, so that a longer limit would fail. The recheck gets a 500, which changes nothing."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(500)))
        self._dormant_since('gone.example', days_ago=5)
        db.session.commit()

        check_instance_health()

        db.session.expire_all()
        assert db.session.query(Instance).filter_by(
            domain='gone.example').first().gone_forever is True

    def test_a_recently_dormant_instance_is_not_marked_gone(self, db_session, monkeypatch):
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(500)))
        self._dormant_since('recent.example', days_ago=4)
        db.session.commit()

        check_instance_health()

        db.session.expire_all()
        assert db.session.query(Instance).filter_by(
            domain='recent.example').first().gone_forever is False

    def test_a_live_instance_is_untouched_by_the_sweep(self, db_session, monkeypatch):
        """The retry date is long past, so only the dormant check keeps this instance out. The fetch raises because the
        recheck counts a failure only then, which would show that the instance was picked.
        """
        def _raise(*args, **kwargs):
            raise RuntimeError('the live instance should never be rechecked')

        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance', _raise)
        instance = _seed_instance('live.example')
        instance.dormant = False
        instance.start_trying_again = utcnow() - timedelta(days=99)
        db.session.commit()

        check_instance_health()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='live.example').first()
        assert reloaded.gone_forever is False
        assert reloaded.failures == 0


class TestCheckInstanceHealthRecheck:
    """A dormant instance is asked again and comes back when it answers properly, from its known nodeinfo address or
    from a new one found by discovery.
    """

    def _dormant_pending_recheck(self, domain, href=None):
        """A dormant instance whose retry date is still ahead, with `href` as its nodeinfo address."""
        instance = _seed_instance(domain)
        instance.dormant = True
        instance.gone_forever = False
        instance.start_trying_again = utcnow() + timedelta(days=1)
        instance.nodeinfo_href = href
        return instance

    def test_a_known_href_returning_software_revives_the_instance(self, db_session, monkeypatch):
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(200, {'software': {'name': 'PieFed', 'version': '1.2.3'}})))
        self._dormant_pending_recheck('back.example', href='https://back.example/nodeinfo/2.0')
        db.session.commit()

        check_instance_health()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='back.example').first()
        assert reloaded.dormant is False
        assert reloaded.start_trying_again is None
        assert reloaded.software == 'piefed'
        assert reloaded.version == '1.2.3'
        assert reloaded.failures == 0

    def test_a_document_without_software_leaves_the_instance_dormant(self, db_session, monkeypatch):
        """The failure count shows that the document was read and found lacking, not that reading it failed."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(200, {'unexpected': True})))
        self._dormant_pending_recheck('quiet.example', href='https://quiet.example/nodeinfo/2.0')
        db.session.commit()

        check_instance_health()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='quiet.example').first()
        assert reloaded.dormant is True
        assert reloaded.failures == 0

    def test_a_non_200_leaves_the_instance_dormant(self, db_session, monkeypatch):
        """The 503 has a valid body, so only its status can keep the instance dormant."""
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(503, {'software': {'name': 'PieFed', 'version': '1.2.3'}})))
        self._dormant_pending_recheck('down.example', href='https://down.example/nodeinfo/2.0')
        db.session.commit()

        check_instance_health()

        db.session.expire_all()
        assert db.session.query(Instance).filter_by(
            domain='down.example').first().dormant is True

    def test_discovery_finds_an_href_and_revives_the_instance(self, db_session, monkeypatch):
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(200, {'links': [
                {'rel': NODEINFO_LINK, 'href': 'https://found.example/nodeinfo/2.0'}]})))
        self._dormant_pending_recheck('found.example', href=None)
        db.session.commit()

        check_instance_health()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='found.example').first()
        assert reloaded.nodeinfo_href == 'https://found.example/nodeinfo/2.0'
        assert reloaded.dormant is False
        assert reloaded.start_trying_again is None

    def test_discovery_matches_the_https_schema_2_0_variant(self, db_session, monkeypatch):
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(200, {'links': [
                {'rel': 'https://nodeinfo.diaspora.software/ns/schema/2.0',
                 'href': 'https://https-variant.example/nodeinfo/2.0'}]})))
        self._dormant_pending_recheck('https-variant.example', href=None)
        db.session.commit()

        check_instance_health()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='https-variant.example').first()
        assert reloaded.nodeinfo_href == 'https://https-variant.example/nodeinfo/2.0'
        assert reloaded.dormant is False

    def test_discovery_matches_the_2_1_schema_variant(self, db_session, monkeypatch):
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(200, {'links': [
                {'rel': 'http://nodeinfo.diaspora.software/ns/schema/2.1',
                 'href': 'https://schema21.example/nodeinfo/2.1'}]})))
        self._dormant_pending_recheck('schema21.example', href=None)
        db.session.commit()

        check_instance_health()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='schema21.example').first()
        assert reloaded.nodeinfo_href == 'https://schema21.example/nodeinfo/2.1'
        assert reloaded.dormant is False

    def test_a_link_list_with_no_match_leaves_the_instance_dormant(self, db_session, monkeypatch):
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            _Recorder(result=_response(200, {'links': [
                {'rel': 'https://example.invalid/other', 'href': 'https://x.example/y'}]})))
        self._dormant_pending_recheck('nomatch.example', href=None)
        db.session.commit()

        check_instance_health()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='nomatch.example').first()
        assert reloaded.nodeinfo_href is None
        assert reloaded.dormant is True

    def test_a_banned_domain_is_skipped_before_any_request(self, db_session, monkeypatch):
        """That the instance stays dormant would prove nothing, so the requests are counted."""
        recorder = _Recorder(result=_response(200, {'software': {'name': 'PieFed', 'version': '1.0'}}))
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance', recorder)
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.instance_banned', lambda domain: True)
        self._dormant_pending_recheck('banned.example', href='https://banned.example/nodeinfo/2.0')
        db.session.commit()

        check_instance_health()

        assert recorder.calls == []

    def test_flipboard_is_skipped_before_any_request(self, db_session, monkeypatch):
        """The domain is not banned here, so only the exception for it can skip the instance."""
        recorder = _Recorder(result=_response(200, {'software': {'name': 'PieFed', 'version': '1.0'}}))
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance', recorder)
        self._dormant_pending_recheck('flipboard.com', href='https://flipboard.com/nodeinfo/2.0')
        db.session.commit()

        check_instance_health()

        assert recorder.calls == []

    def test_a_raising_request_counts_a_failure(self, db_session, monkeypatch):
        def _raise(*args, **kwargs):
            raise RuntimeError('recheck exploded')

        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance', _raise)
        self._dormant_pending_recheck('bad-one.example', href='https://bad-one.example/nodeinfo/2.0')
        db.session.commit()

        check_instance_health()

        db.session.expire_all()
        assert db.session.query(Instance).filter_by(
            domain='bad-one.example').first().failures == 1

    def test_a_raising_request_does_not_end_the_sweep(self, db_session, monkeypatch):
        """The task commits after each instance, so the second failure's rollback does not undo the first one's count.
        """
        attempted = []

        def _raise(*args, **kwargs):
            attempted.append(args[1].domain if len(args) > 1 else kwargs['instance'].domain)
            raise RuntimeError('recheck exploded')

        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance', _raise)
        self._dormant_pending_recheck('bad-one.example', href='https://bad-one.example/nodeinfo/2.0')
        self._dormant_pending_recheck('bad-two.example', href='https://bad-two.example/nodeinfo/2.0')
        db.session.commit()

        check_instance_health()

        assert set(attempted) == {'bad-one.example', 'bad-two.example'}
        db.session.expire_all()
        assert [i.failures for i in db.session.query(Instance).filter(
            Instance.domain.in_(['bad-one.example', 'bad-two.example']))] == [1, 1]

    def test_a_later_raise_does_not_undo_an_earlier_revival(self, db_session, monkeypatch):
        """The instance that comes back is created first, so that the failure comes after it."""
        def _fetch(uri, *args, **kwargs):
            if 'bad.example' in uri:
                raise RuntimeError('recheck exploded')
            return _response(200, {'software': {'name': 'PieFed', 'version': '1.0'}})

        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance', _fetch)
        self._dormant_pending_recheck('back.example', href='https://back.example/nodeinfo/2.0')
        db.session.commit()
        self._dormant_pending_recheck('bad.example', href='https://bad.example/nodeinfo/2.0')
        db.session.commit()

        check_instance_health()

        db.session.expire_all()
        assert db.session.query(Instance).filter_by(domain='back.example').first().dormant is False
        assert db.session.query(Instance).filter_by(domain='bad.example').first().failures == 1

    def test_a_raising_banned_check_rolls_back_and_reraises(self, db_session, monkeypatch):
        """The ban check runs before the handling of a single instance's errors, so its failure reaches the task's own.
        The rollback is recorded because the exception alone would look the same without that handling.
        """
        def _raise(domain):
            raise RuntimeError('banned check exploded')

        monkeypatch.setattr('app.shared.tasks.maintenance.instance_banned', _raise)
        self._dormant_pending_recheck('outer-handler.example', href='https://outer-handler.example/nodeinfo/2.0')
        db.session.commit()

        rollback_calls = []
        original_rollback = Session.rollback

        def _spy_rollback(self_session, *args, **kwargs):
            rollback_calls.append(self_session)
            return original_rollback(self_session, *args, **kwargs)

        monkeypatch.setattr(Session, 'rollback', _spy_rollback)
        rollback_calls.clear()

        with pytest.raises(RuntimeError, match='banned check exploded'):
            check_instance_health()

        assert rollback_calls, "session.rollback() at :502 did not run"


class TestVersionAtLeast:
    """Versions are compared number by number."""

    def test_a_double_digit_patch_outranks_a_single_digit_one(self):
        """As text, '0.19.10' comes before '0.19.4'."""
        assert _version_at_least('0.19.10', '0.19.4') is True

    def test_an_older_release_does_not_qualify(self):
        assert _version_at_least('0.18.9', '0.19.4') is False

    def test_an_exact_match_qualifies(self):
        assert _version_at_least('0.19.4', '0.19.4') is True

    def test_a_missing_segment_is_treated_as_zero(self):
        assert _version_at_least('1', '1.0.0') is True

    def test_a_non_numeric_suffix_does_not_raise(self):
        assert _version_at_least('1.2.3-rc1', '1.2.3') is True
