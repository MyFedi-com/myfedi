"""The nightly discovery run logs how long each part took, as daily-maintenance logs its steps.

`refresh_discovery` logs one line per directory source, `flask sync_discovery` one per phase (channels, their polls,
people, their polls), so a slow night shows which part was slow. A part that raises still logs its time.
"""
import pytest

from app import cli
from app.discovery import cli as discovery_cli, refresh
from app.discovery.timing import timed


def _timings(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith('discovery: ') and ' took ' in r.getMessage()]


def test_each_refresh_source_logs_its_time(app, db_session, monkeypatch, caplog):
    monkeypatch.setattr(refresh, 'peertube_isolated_hosts', lambda: frozenset())
    for source in list(refresh.FETCHERS):
        monkeypatch.setitem(refresh.FETCHERS, source, lambda exclude: [])

    with caplog.at_level('INFO'):
        refresh.refresh_discovery()

    logged = _timings(caplog)
    assert [line.split(' took ')[0] for line in logged] == [f'discovery: refresh {s}' for s in refresh.FETCHERS]
    assert all(line.endswith('s') for line in logged)


def test_a_source_that_fails_still_logs_its_time_and_the_rest_run(app, db_session, monkeypatch, caplog):
    monkeypatch.setattr(refresh, 'peertube_isolated_hosts', lambda: frozenset())
    sources = list(refresh.FETCHERS)
    for source in sources:
        monkeypatch.setitem(refresh.FETCHERS, source, lambda exclude: [])

    def broken(exclude):
        raise RuntimeError('directory down')

    monkeypatch.setitem(refresh.FETCHERS, sources[0], broken)

    with caplog.at_level('INFO'):
        results = refresh.refresh_discovery()

    assert results[sources[0]] == 'failed'
    assert len(_timings(caplog)) == len(sources)


def test_each_sync_phase_logs_its_time(app, db_session, monkeypatch, caplog):
    monkeypatch.setattr(discovery_cli, 'reconcile_sync',
                        lambda: {'added': 0, 'dropped': 0, 'refollowed': 0, 'failed_hosts': []})
    monkeypatch.setattr(discovery_cli, 'enqueue_polls', lambda: 3)
    monkeypatch.setattr(discovery_cli, 'reconcile_people',
                        lambda: {'added': 1, 'dropped': 0, 'refollowed': 0, 'failed_hosts': []})
    monkeypatch.setattr(discovery_cli, 'enqueue_person_polls', lambda: 4)
    cli.register(app)

    with caplog.at_level('INFO'):
        result = app.test_cli_runner().invoke(args=['sync_discovery'])

    assert result.exit_code == 0, result.output
    assert [line.split(' took ')[0] for line in _timings(caplog)] == [
        'discovery: sync channels', 'discovery: queue channel polls', 'discovery: sync people',
        'discovery: queue people polls']
    assert 'polls queued: 3' in result.output and 'people polls queued: 4' in result.output


def test_a_block_that_raises_still_logs_its_time(app, caplog):
    with caplog.at_level('INFO'), pytest.raises(ValueError):
        with timed('a part'):
            raise ValueError('boom')

    assert [line.split(' took ')[0] for line in _timings(caplog)] == ['discovery: a part']
