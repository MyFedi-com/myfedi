"""What the route oracle's budget times: a warm request, and nothing else. The snapshot restore after each input is the
harness's own work, and on a loaded database it can take longer than the request.
"""
import time
from pathlib import Path

import pytest

from tests.fuzz import routes

SEED = Path(__file__).parent / 'fuzz' / 'corpus' / 'routes_peertube' / 'rule-921e21f0'   # GET .../accounts/<h>/videos
RESTORE_PAUSE_S = 2.0


def test_the_budget_times_the_request_not_the_restore(db_session, monkeypatch):
    routes.prepare(force=True)
    try:
        routes.check('peertube', SEED.read_bytes())   # warm: the first request of a process compiles and caches
        real = routes.restore

        def slow_restore():
            time.sleep(RESTORE_PAUSE_S)
            real()

        monkeypatch.setattr(routes, 'restore', slow_restore)
        _label, elapsed_ms = routes.check('peertube', SEED.read_bytes())
        assert elapsed_ms < RESTORE_PAUSE_S * 1000, elapsed_ms
    finally:
        monkeypatch.undo()
        routes.forget()


def _slow_view(app, monkeypatch, slow_calls):
    """The seed's view, slowed by RESTORE_PAUSE_S on its first `slow_calls` calls (all of them for None)."""
    endpoint = 'peertube.account_videos'
    real, calls = app.view_functions[endpoint], []

    def view(*args, **kwargs):
        calls.append(1)
        if slow_calls is None or len(calls) <= slow_calls:
            time.sleep(RESTORE_PAUSE_S)
        return real(*args, **kwargs)

    monkeypatch.setitem(app.view_functions, endpoint, view)
    return calls


def test_a_routes_first_request_in_a_process_is_its_warm_up_not_its_time(app, db_session, monkeypatch):
    """A route's first request in a process compiles its templates and queries and fills its caches, which can take many
    times as long as a warm request. So a route new to the process is asked once untimed first.
    """
    monkeypatch.setattr(routes, '_WARM_RULES', set(), raising=False)
    routes.prepare(force=True)
    try:
        calls = _slow_view(app, monkeypatch, slow_calls=1)
        _label, elapsed_ms = routes.check('peertube', SEED.read_bytes())
        assert elapsed_ms < RESTORE_PAUSE_S * 1000 and len(calls) == 2
        _label, elapsed_ms = routes.check('peertube', SEED.read_bytes())
        assert len(calls) == 3   # warm now: asked once
    finally:
        monkeypatch.undo()
        routes.forget()


def test_a_route_slow_every_time_is_still_timed_slow(app, db_session, monkeypatch):
    monkeypatch.setattr(routes, '_WARM_RULES', set(), raising=False)
    routes.prepare(force=True)
    try:
        _slow_view(app, monkeypatch, slow_calls=None)
        _label, elapsed_ms = routes.check('peertube', SEED.read_bytes())
        assert elapsed_ms >= RESTORE_PAUSE_S * 1000
    finally:
        monkeypatch.undo()
        routes.forget()


def _timed(monkeypatch, *times_ms):
    """The web target's check with routes.check answering `times_ms` in turn: the times it was asked for."""
    from tests.fuzz.targets.routes import TARGETS
    answers, asked = iter(times_ms), []

    def check(family, data):
        asked.append(family)
        return 'GET /x as nobody', next(answers)

    monkeypatch.setattr(routes, 'check', check)
    return next(target for target in TARGETS if target.name == 'routes_web').check, asked


def test_a_request_within_budget_is_asked_once(monkeypatch):
    check, asked = _timed(monkeypatch, 100.0)
    check(b'')
    assert asked == ['web']


def test_one_stall_over_budget_is_timed_again_and_the_faster_kept(monkeypatch):
    check, asked = _timed(monkeypatch, 4161.0, 107.0)  # one stall, as on a loaded machine
    check(b'')
    assert asked == ['web', 'web']


def test_a_request_over_budget_both_times_is_a_finding(monkeypatch):
    check, asked = _timed(monkeypatch, 60000.0, 50000.0)   # over the budget on any machine's slowdown
    with pytest.raises(AssertionError, match=r'GET /x as nobody took 50000 ms, over its 4000 ms budget'):
        check(b'')
    assert asked == ['web', 'web']
