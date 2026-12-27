"""`task_selector`, which queues the tasks of `app/shared/tasks` that its TASKS table names.

Celery runs eagerly under test, so a queued task and a directly called one both run at once. The return value tells them
apart: a queued call returns None, a direct one the task's own result.

`task_selector` looks the task up by name in Celery's registry at call time, so a stub put there is what it calls. Every
name in TASKS must be registered there once the app is imported.
"""

import importlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import current_app

from app.extensions import celery
from app.shared.tasks import TASKS, task_selector

_SENTINEL = object()


def _stub_report_post(monkeypatch):
    """Register a stub under `report_post`'s name. It appends its kwargs to the returned object's `calls` and returns
    `_SENTINEL`, which shows that the task was called directly.
    """
    record = SimpleNamespace(calls=[])

    def _stub(**kwargs):
        record.calls.append(kwargs)
        return _SENTINEL

    monkeypatch.setitem(celery.tasks, 'app.shared.tasks.flags.report_post', _stub)
    return record


def test_send_async_false_dispatches_synchronously_and_returns(
        db_session, monkeypatch):
    record = _stub_report_post(monkeypatch)

    result = task_selector('report_post', send_async=False, user_id=1,
                           post_id=2, summary='spam', instance_ids=[])

    assert result is _SENTINEL
    assert record.calls == [{'send_async': False, 'user_id': 1, 'post_id': 2,
                             'summary': 'spam', 'instance_ids': []}]


def test_debug_forces_synchronous_dispatch_despite_send_async_true(
        db_session, monkeypatch):
    """`send_async=True` still returns the task's result in debug mode, so the call was direct. Flask's `debug` reads
    `config['DEBUG']`.
    """
    record = _stub_report_post(monkeypatch)
    monkeypatch.setitem(current_app.config, 'DEBUG', True)

    result = task_selector('report_post', send_async=True, user_id=1,
                           post_id=2, summary='spam', instance_ids=[])

    assert result is _SENTINEL
    assert record.calls[0]['send_async'] is False


def test_an_unknown_task_key_raises_KeyError(db_session, monkeypatch):
    """A misspelled key must fail at the call site, not silently do nothing."""
    _stub_report_post(monkeypatch)

    with pytest.raises(KeyError):
        task_selector('report_psot', send_async=False, user_id=1)


@pytest.mark.parametrize('key', TASKS)
def test_each_key_names_the_registered_task_of_its_module(app, key):
    module, function = TASKS[key].split('.')
    defined = getattr(importlib.import_module(f'app.shared.tasks.{module}'), function)
    assert celery.tasks[f'app.shared.tasks.{TASKS[key]}'].run is defined.run


def test_importing_app_registers_every_task():
    """In a process of its own: here other tests import the task modules too, and hide it when `app` does not. A web
    process that has not registered a task cannot queue it."""
    program = ('import json, app; from app.extensions import celery; from app.shared.tasks import TASKS; '
               'print(json.dumps([t for t in TASKS.values() if f"app.shared.tasks.{t}" not in celery.tasks]))')
    done = subprocess.run([sys.executable, '-c', program],  # noqa: S603 - the program above
                          cwd=Path(__file__).parent.parent, capture_output=True,
                          text=True, timeout=50)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.splitlines()[-1]) == []
