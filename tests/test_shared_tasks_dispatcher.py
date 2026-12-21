"""`task_selector` -- the dispatcher every task in this package routes through.

`app/shared/tasks/__init__.py`. Until this file existed two of its statements were
not covered: the debug override (`:63` below; the numbers are of that time) and the
SYNCHRONOUS dispatch arm (`:68`).

WHY THOSE TWO AND NOT THE OTHERS. `tests/conftest.py` sets `task_always_eager`,
so `:66`'s `.delay()` already runs synchronously in every test that goes
through this function -- which is exactly why `:66` was covered and `:68` was
not. And `current_app.debug` is False under test, so `:63` never ran.

THE TWO ARMS ARE INDISTINGUISHABLE BY SIDE EFFECT AND DISTINGUISHABLE ONLY BY
RETURN VALUE. Under eager Celery both `:66` and `:68` execute the task
synchronously, so "the task ran" is true under either. `:66` falls off the end
and returns None; `:68` returns the task's own return value. Every test here
asserts on the RETURN, because asserting the task ran would pass under both
arms -- the vacuous shape this campaign exists to catch.

HOW THE STUB REACHES THE DISPATCHER. `task_selector` looks a task up in Celery's
registry (`celery.tasks`) by name when it is called, so a stub put there under
the task's name is what it finds. The stub cannot be used to exercise `:66`,
which calls `.delay()` on a Celery task object a plain function does not have --
but `:66` needs no test, having been covered incidentally all along.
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
    """Register a recording stub under `report_post`'s name.

    Returns `SimpleNamespace(calls=[])`; the stub appends its kwargs and
    returns `_SENTINEL`, which is what makes `:68`'s return observable.
    """
    record = SimpleNamespace(calls=[])

    def _stub(**kwargs):
        record.calls.append(kwargs)
        return _SENTINEL

    monkeypatch.setitem(celery.tasks, 'app.shared.tasks.flags.report_post', _stub)
    return record


def test_send_async_false_dispatches_synchronously_and_returns(
        db_session, monkeypatch):
    """`:68`, reached by `send_async=False`.

    THE RETURN IS THE ASSERTION. `:66` returns None; `:68` returns the task's
    value. Asserting only that the stub was called would pass under either arm,
    because `task_always_eager` makes `.delay()` synchronous too.
    """
    record = _stub_report_post(monkeypatch)

    result = task_selector('report_post', send_async=False, user_id=1,
                           post_id=2, summary='spam', instance_ids=[])

    assert result is _SENTINEL
    assert record.calls == [{'send_async': False, 'user_id': 1, 'post_id': 2,
                             'summary': 'spam', 'instance_ids': []}]


def test_debug_forces_synchronous_dispatch_despite_send_async_true(
        db_session, monkeypatch):
    """`:63`, and the arc `(62,63)`.

    THIS TEST IS ALSO A `:68` TEST, AND THAT IS THE POINT. `:63` sets
    `send_async = False`, so `:65` then takes the else arm. Passing
    `send_async=True` and still getting `_SENTINEL` back is what proves the
    override happened -- with debug False, the same call would take `:66` and
    return None.

    The stub records what it was called with, so the assertion also pins that
    the OVERRIDDEN value is what reaches the task, not the caller's `True`.

    Flask's `debug` is a property backed by `config['DEBUG']` (see
    `flask.Flask.debug`'s getter/setter in Flask 3.1.3), so setting the config
    key is what `current_app.debug` actually reads at `:62`.
    """
    record = _stub_report_post(monkeypatch)
    monkeypatch.setitem(current_app.config, 'DEBUG', True)

    result = task_selector('report_post', send_async=True, user_id=1,
                           post_id=2, summary='spam', instance_ids=[])

    assert result is _SENTINEL
    assert record.calls[0]['send_async'] is False


def test_an_unknown_task_key_raises_KeyError(db_session, monkeypatch):
    """`TASKS[task_key]` with a key the dict does not carry.

    A dispatcher's failure mode for a typo'd key, asserted by a NATURAL raise
    rather than an injected one. This is the behaviour that makes a
    misspelled key loud at the call site instead of silently doing nothing.
    """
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
