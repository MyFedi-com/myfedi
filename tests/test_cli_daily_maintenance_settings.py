"""The two optional steps of the daily maintenance commands (app/cli.py), refreshing the instance chooser and adding
remote communities, run only when their settings are on.

`daily-maintenance` is what daily.sh runs; `daily-maintenance-celery` is the queued variant, which runs the steps in
place in debug mode. tests/test_daily_maintenance_resilience.py covers failures.
"""
import inspect
import re
from unittest.mock import MagicMock

import pytest

from app import cli
from tests.test_daily_maintenance_resilience import _invoke, _step_names, _stub_steps

OPTIONAL = ('refresh_instance_chooser', 'add_remote_communities')


@pytest.mark.parametrize('on', [(), ('enable_instance_chooser',), ('auto_add_remote_communities',),
                                ('enable_instance_chooser', 'auto_add_remote_communities')])
def test_daily_maintenance_runs_an_optional_step_only_when_its_setting_is_on(app, monkeypatch, on):
    ran, cron_log = _stub_steps(monkeypatch)
    monkeypatch.setattr(cli, 'get_setting', lambda name, default=None: name in on)
    wanted = {'refresh_instance_chooser': 'enable_instance_chooser' in on,
              'add_remote_communities': 'auto_add_remote_communities' in on}

    result = _invoke(app)

    assert result.exit_code == 0, result.output
    assert ran == [name for name in _step_names() if wanted.get(name, True)]
    cron_log.assert_called_once_with('daily_maintenance')


def _celery_steps():
    """Every step `daily_maintenance_celery` calls, read from its source: (name, queued)."""
    source = inspect.getsource(cli.register)
    body = source[source.index("@app.cli.command('daily-maintenance-celery')"):]
    body = body[:body.index('@app.cli.command', 1)]
    return sorted(set(re.findall(r'^\s+(\w+)(?:\.delay)?\(\)$', body, re.MULTILINE)))


@pytest.mark.parametrize('debug', [True, False])
@pytest.mark.parametrize('settings_on', [True, False])
def test_daily_maintenance_celery_runs_or_queues_each_step(app, monkeypatch, debug, settings_on):
    called = []
    for name in _celery_steps():
        recorder = MagicMock(side_effect=lambda name=name: called.append((name, 'ran')))
        recorder.delay = MagicMock(side_effect=lambda name=name: called.append((name, 'queued')))
        monkeypatch.setattr(cli, name, recorder)
    monkeypatch.setattr(cli, 'get_setting', lambda name, default=None: settings_on)
    monkeypatch.setattr(cli, 'log_cron_task_to_db', MagicMock())
    monkeypatch.setattr(cli, 'sleep', lambda seconds: called.append(('sleep', 'ran')))
    monkeypatch.setattr(cli.plugins, 'fire_hook', lambda name: called.append((name, 'fired')))
    monkeypatch.setitem(app.config, 'DEBUG', debug)
    cli.register(app)

    result = app.test_cli_runner().invoke(args=['daily-maintenance-celery'])

    assert result.exit_code == 0, result.output
    mode = 'ran' if debug else 'queued'
    names = [name for name, how in called if how == mode]
    assert all(how in (mode, 'fired') for name, how in called if name != 'sleep')
    assert (('sleep', 'ran') in called) is (not debug)
    for optional in OPTIONAL:
        assert (optional in names) is settings_on
    assert 'cleanup_old_notifications' in names and called[-1] == ('cron_daily', 'fired')
    cli.log_cron_task_to_db.assert_called_once_with('daily_maintenance_celery')
