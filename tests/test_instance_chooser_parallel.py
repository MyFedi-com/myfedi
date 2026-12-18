"""`refresh_instance_chooser` asks the peers `INSTANCE_CHOOSER_FETCHES` at a time, not one after another.

Asked in turn, every slow or dead peer added its 10 s timeout and 20 s retry to the daily job (7 minutes of it on
one database). Now the requests run in a thread pool of that size (config, default 4, the Owner's choice of
2026-12-18), each in a copy of the caller's context, so the app and the acting domain hold there too; the answers are
written in the shuffled order on the task's own session, which the pool never touches. A domain listed twice is asked
once, and a run that fails asks no more peers. The row-writing behaviour itself is tested in
tests/test_shared_tasks_maintenance_external.py::TestRefreshInstanceChooser.
"""
import threading
import time

import httpx
import pytest

from app import db
from app.models import InstanceChooser
from app.shared.tasks import maintenance
from app.shared.tasks.maintenance import refresh_instance_chooser
from app.storefront import current_storefront

LIST = 'https://piefed.social/static/media/known_instances.json'


def _nodes(*domains):
    return [{'domain': d, 'uptime_alltime': 99} for d in domains]


class _Peers:
    """Stands in for `get_request`: answers the list, then each peer after `delay`, recording what it saw."""

    def __init__(self, domains, delay=0.0, fail=(), gate=0):
        self.domains, self.delay, self.fail = list(domains), delay, set(fail)
        self.lock = threading.Lock()
        self.gate, self.open = gate, threading.Event()   # with a gate, requests wait until that many are in flight
        self.in_flight = self.most_in_flight = 0
        self.asked, self.threads, self.acting = [], set(), set()

    def __call__(self, uri, *args, **kwargs):
        request = httpx.Request('GET', uri)
        if uri.startswith(LIST):
            return httpx.Response(200, json=_nodes(*self.domains), request=request)
        domain = uri.split('/')[2]
        with self.lock:
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
            self.asked.append(domain)
            self.threads.add(threading.current_thread().name)
            self.acting.add(current_storefront().is_primary)
            if self.in_flight >= self.gate:
                self.open.set()
        try:
            self.open.wait(timeout=10)   # never reached in time: the assertion on most_in_flight says so
            time.sleep(self.delay)
            if domain in self.fail:
                raise httpx.ConnectError('refused')
            return httpx.Response(200, json={'nsfw': False, 'newbie_friendly': False}, request=request)
        finally:
            with self.lock:
                self.in_flight -= 1


@pytest.fixture
def peers(monkeypatch):
    def install(domains, **kwargs):
        stand_in = _Peers(domains, **kwargs)
        monkeypatch.setattr(maintenance, 'get_request', stand_in)
        return stand_in
    return install


def _rows():
    db.session.expire_all()
    return {row.domain for row in db.session.query(InstanceChooser).all()}


def test_the_default_is_four_at_once(app):
    assert app.config['INSTANCE_CHOOSER_FETCHES'] == 4


@pytest.mark.parametrize('limit', [1, 3])
def test_no_more_than_the_configured_number_are_asked_at_once(db_session, app, peers, monkeypatch, limit):
    monkeypatch.setitem(app.config, 'INSTANCE_CHOOSER_FETCHES', limit)
    domains = [f'peer{n}.example' for n in range(8)]
    stand_in = peers(domains, gate=limit)

    refresh_instance_chooser()

    assert stand_in.most_in_flight == limit   # the gate opens only once `limit` are in flight; never more
    assert sorted(stand_in.asked) == sorted(domains)
    assert all(name.startswith('instance-chooser') for name in stand_in.threads)
    assert _rows() == set(domains)


def test_each_request_runs_in_the_callers_context(db_session, peers):
    """`@acting_as_primary()` holds in the pool's threads: each request runs in a copy of the caller's context."""
    stand_in = peers(['peer1.example', 'peer2.example'])

    refresh_instance_chooser()

    assert stand_in.acting == {True}


def test_answers_are_written_in_the_shuffled_order(db_session, peers, monkeypatch):
    order = []
    monkeypatch.setattr(maintenance.random, 'shuffle', lambda nodes: nodes.reverse())
    real = maintenance.refresh_chooser_rows

    def recording(session, nodes, futures):
        order.extend(domain for _, domain in nodes)
        return real(session, nodes, futures)

    monkeypatch.setattr(maintenance, 'refresh_chooser_rows', recording)
    peers(['a.example', 'b.example', 'c.example'])

    refresh_instance_chooser()

    assert order == ['c.example', 'b.example', 'a.example']


def test_a_domain_listed_twice_is_asked_once(db_session, peers):
    stand_in = peers(['peer.example', 'other.example', 'peer.example'])

    refresh_instance_chooser()

    assert sorted(stand_in.asked) == ['other.example', 'peer.example']
    assert _rows() == {'other.example', 'peer.example'}


def test_a_peer_that_cannot_be_reached_loses_its_row_and_the_rest_are_kept(db_session, peers, caplog):
    db.session.add(InstanceChooser(domain='down.example'))
    db.session.commit()
    peers(['up.example', 'down.example'], fail={'down.example'})

    with caplog.at_level('WARNING'):
        refresh_instance_chooser()

    assert _rows() == {'up.example'}
    assert any('Failed to connect to down.example: refused' in r.getMessage() for r in caplog.records)


def test_a_run_that_fails_asks_no_more_peers(db_session, app, peers, monkeypatch):
    monkeypatch.setitem(app.config, 'INSTANCE_CHOOSER_FETCHES', 1)
    stand_in = peers([f'peer{n}.example' for n in range(6)], delay=0.05)

    def failing(session, nodes, futures):
        futures[0].result()
        raise RuntimeError('the database went away')

    monkeypatch.setattr(maintenance, 'refresh_chooser_rows', failing)

    with pytest.raises(RuntimeError, match='the database went away'):
        refresh_instance_chooser()

    assert len(stand_in.asked) < 6   # the queued requests were cancelled, not left to run
