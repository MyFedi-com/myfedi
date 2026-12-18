"""`flask daily-maintenance` keeps going when one step fails, and the content-retention sweep survives a deadlock.

A live run died in `remove_old_community_content` when Postgres picked its `delete_post` commit to break a deadlock
with incoming traffic on the same community row (SQLSTATE 40P01). The exception ended the whole command, so every
later step (subscription expiry, unbans, stats, ...) was skipped for the day, and the traceback had scrolled out of
the scheduler's failure mail. Now:

- each step of `daily_maintenance` runs on its own (`run`): a failure is logged with its traceback, the remaining
  steps still run, and the command exits 1 naming the failed steps, without logging itself as run;
- `retry_on_deadlock` tries a post deletion again after a deadlock, up to `DEADLOCK_ATTEMPTS` times in all.
"""
import inspect
import re
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import OperationalError

from app import cli, db
from app.models import Community, Post, utcnow
from app.shared.tasks import maintenance
from app.shared.tasks.maintenance import (
    DEADLOCK_ATTEMPTS, is_deadlock, remove_old_community_content, retry_on_deadlock,
)
from tests.factories import make_community, make_instance, make_post, make_user


class _PgError(Exception):
    def __init__(self, pgcode=None, sqlstate=None):
        super().__init__('database error')
        if pgcode is not None:
            self.pgcode = pgcode
        if sqlstate is not None:
            self.sqlstate = sqlstate


def _deadlock():
    return OperationalError('UPDATE community SET post_count=...', {}, _PgError(pgcode='40P01'))


def _other_operational_error():
    return OperationalError('SELECT 1', {}, _PgError(pgcode='57P01'))   # admin shutdown: not worth retrying


# ---------------------------------------------------------------------------------------------------------------
# daily_maintenance: one failing step no longer stops the rest


def _steps():
    """(name, queued) for every step `daily_maintenance` hands to `run`, read from its source so a new step is
    covered too. `queued` is true for `run(x.delay)`."""
    source = inspect.getsource(cli.register)
    body = source[source.index("@app.cli.command('daily-maintenance')"):]
    body = body[:body.index('@app.cli.command', 1)]
    steps = [(name, bool(delay)) for name, delay in re.findall(r'(?<!def )\brun\((\w+)(\.delay)?\)', body)]
    assert len(steps) > 20, steps   # the regex still matches the function's shape
    return steps


def _step_names():
    return [name for name, _ in _steps()]


def _stub_steps(monkeypatch, failing=()):
    """Replace every step with a recorder; the ones in `failing` raise. Returns the call order and the cron log."""
    ran = []

    def make(name):
        def step(*args, **kwargs):
            ran.append(name)
            if name in failing:
                raise RuntimeError(f'{name} broke')
        step.__name__ = name
        return step

    for name, queued in _steps():
        monkeypatch.setattr(cli, name, SimpleNamespace(delay=make(name)) if queued else make(name))
    cron_log = MagicMock()
    monkeypatch.setattr(cli, 'log_cron_task_to_db', cron_log)
    monkeypatch.setattr(cli, 'get_setting', lambda *a, **k: False)
    monkeypatch.setattr(cli, 'sleep', lambda *_: None)
    return ran, cron_log


def _invoke(app):
    cli.register(app)   # pyfedi.py registers the commands; the test app has none
    return app.test_cli_runner().invoke(args=['daily-maintenance'])


def test_every_step_runs_and_the_run_is_logged_when_none_fails(app, monkeypatch):
    ran, cron_log = _stub_steps(monkeypatch)

    result = _invoke(app)

    assert result.exit_code == 0, result.output
    assert ran == [n for n in _step_names() if n not in ('refresh_instance_chooser', 'add_remote_communities')]
    cron_log.assert_called_once_with('daily_maintenance')


def test_a_failing_step_does_not_stop_the_steps_after_it(app, monkeypatch):
    """The regression: before `run`, the exception ended the command at the failing step."""
    ran, cron_log = _stub_steps(monkeypatch, failing={'remove_old_community_content'})

    result = _invoke(app)

    assert ran.index('remove_old_community_content') < ran.index('end_expired_subscriptions')
    assert ran[-1] == 'bluesky_slots'   # the last step still ran
    assert result.exit_code == 1
    assert 'daily-maintenance: 1 step(s) failed: remove_old_community_content' in result.stderr
    cron_log.assert_not_called()   # a partial run is not logged as run, so the admin still sees it as overdue


def test_each_failure_is_logged_with_its_traceback(app, monkeypatch, caplog):
    _stub_steps(monkeypatch, failing={'cleanup_send_queue', 'archive_old_users'})

    with caplog.at_level('ERROR'):
        result = _invoke(app)

    failures = [r for r in caplog.records if r.getMessage().startswith('daily-maintenance:')]
    assert [r.getMessage() for r in failures] == ['daily-maintenance: cleanup_send_queue failed',
                                                  'daily-maintenance: archive_old_users failed']
    assert all(r.exc_info and 'broke' in str(r.exc_info[1]) for r in failures)
    assert 'failed: cleanup_send_queue, archive_old_users' in result.stderr
    assert result.exit_code == 1


def test_a_failing_queued_step_is_named_by_its_task(app, monkeypatch):
    _stub_steps(monkeypatch, failing={'check_instance_health'})

    result = _invoke(app)

    assert result.exit_code == 1
    assert 'failed: check_instance_health' in result.stderr


def test_a_failed_step_drops_what_it_left_in_the_session(app, monkeypatch):
    """`pwn_bots` and `bluesky_slots` share a checkpoint, so only `run` can clear the session between them."""
    ran, _ = _stub_steps(monkeypatch, failing={'pwn_bots'})
    real_remove = db.session.remove

    def remove():
        ran.append('session removed')
        real_remove()

    monkeypatch.setattr(db.session, 'remove', remove)
    result = _invoke(app)

    assert result.exit_code == 1
    assert ran[ran.index('pwn_bots'):] == ['pwn_bots', 'session removed', 'bluesky_slots', 'session removed']


def test_each_step_logs_its_start_and_how_long_it_took(app, monkeypatch, caplog):
    """A long run shows in the log which step it is in, and each step's time: the step lines were only prints, held
    in the pipe's buffer until the command ended, so a run that was stopped left none."""
    _stub_steps(monkeypatch, failing={'cleanup_send_queue'})
    clock = iter(range(0, 1000, 2))   # each step takes 2 s on this clock
    monkeypatch.setattr(cli, 'perf_counter', lambda: next(clock) * 1.0)

    with caplog.at_level('INFO'):
        result = _invoke(app)

    assert result.exit_code == 1
    lines = [r.getMessage() for r in caplog.records if r.levelname == 'INFO' and r.getMessage().startswith('daily-maintenance:')]
    names = [n for n in _step_names() if n not in ('refresh_instance_chooser', 'add_remote_communities')]
    assert lines == [line for n in names for line in (f'daily-maintenance: {n} started', f'daily-maintenance: {n} took 2.0s')]


def test_the_step_checkpoints_are_flushed_as_they_are_printed(app, monkeypatch):
    _stub_steps(monkeypatch)
    printed = []
    monkeypatch.setattr('builtins.print', lambda *args, **kwargs: printed.append((args, kwargs)))

    _invoke(app)

    checkpoints = [kwargs for args, kwargs in printed if args and str(args[0]).split(' ')[0] in ('1', 'Finished')]
    assert len(checkpoints) == 2 and all(kwargs.get('flush') is True for kwargs in checkpoints)


class TestMaintenanceStepName:
    def test_a_plain_function_is_named_by_its_name(self):
        def cleanup():
            pass
        assert cli.maintenance_step_name(cleanup) == 'cleanup'

    def test_a_task_is_named_by_its_task_name(self):
        assert cli.maintenance_step_name(SimpleNamespace(name='app.tasks.cleanup')) == 'app.tasks.cleanup'

    def test_a_tasks_delay_is_named_by_the_task(self):
        assert cli.maintenance_step_name(remove_old_community_content.delay) == remove_old_community_content.name

    def test_a_bound_method_that_is_not_delay_keeps_its_own_name(self):
        class Job:
            name = 'the job'

            def go(self):
                pass
        assert cli.maintenance_step_name(Job().go) == 'go'

    def test_anything_else_falls_back_to_its_text(self):
        class Nameless:
            def __call__(self):
                pass

            def __str__(self):
                return 'nameless step'
        assert cli.maintenance_step_name(Nameless()) == 'nameless step'


# ---------------------------------------------------------------------------------------------------------------
# retry_on_deadlock


class TestIsDeadlock:
    def test_psycopg2s_pgcode(self):
        assert is_deadlock(_deadlock())

    def test_psycopg3s_sqlstate(self):
        assert is_deadlock(OperationalError('x', {}, _PgError(sqlstate='40P01')))

    def test_another_sqlstate_is_not_a_deadlock(self):
        assert not is_deadlock(_other_operational_error())

    def test_an_error_without_a_driver_error_is_not_a_deadlock(self):
        assert not is_deadlock(OperationalError('x', {}, None))


@pytest.fixture
def sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(maintenance, 'time', SimpleNamespace(sleep=slept.append))
    return slept


class TestRetryOnDeadlock:
    def test_success_first_time_returns_the_result_without_a_rollback(self, sleeps):
        session = MagicMock()
        assert retry_on_deadlock(session, lambda a, b: a + b, 2, 3) == 5
        session.rollback.assert_not_called()
        assert sleeps == []

    def test_a_deadlock_rolls_back_and_tries_again(self, app, sleeps):
        session = MagicMock()
        calls = []

        def work(post_id):
            calls.append(post_id)
            if len(calls) == 1:
                raise _deadlock()
            return 'done'

        with app.app_context():
            assert retry_on_deadlock(session, work, 7) == 'done'
        assert calls == [7, 7]
        session.rollback.assert_called_once()
        assert sleeps == [1]

    def test_a_deadlock_every_time_is_raised_after_the_last_attempt(self, app, sleeps):
        session = MagicMock()
        calls = []

        def work():
            calls.append(1)
            raise _deadlock()

        with app.app_context(), pytest.raises(OperationalError):
            retry_on_deadlock(session, work)
        assert len(calls) == DEADLOCK_ATTEMPTS
        assert session.rollback.call_count == DEADLOCK_ATTEMPTS - 1
        assert sleeps == list(range(1, DEADLOCK_ATTEMPTS))   # backs off a little more each time

    def test_any_other_database_error_is_raised_at_once(self, sleeps):
        session = MagicMock()
        calls = []

        def work():
            calls.append(1)
            raise _other_operational_error()

        with pytest.raises(OperationalError):
            retry_on_deadlock(session, work)
        assert calls == [1]
        session.rollback.assert_not_called()

    def test_a_non_database_error_is_not_caught(self, sleeps):
        with pytest.raises(ValueError):
            retry_on_deadlock(MagicMock(), lambda: (_ for _ in ()).throw(ValueError('no')))

    def test_the_retry_is_logged(self, app, sleeps, caplog):
        attempts = iter([_deadlock(), None])

        class Work:   # a callable without __name__ still gets a readable log line
            def __call__(self, post_id):
                if (exc := next(attempts)) is not None:
                    raise exc

        with app.app_context(), caplog.at_level('WARNING'):
            retry_on_deadlock(MagicMock(), Work(), 42)
        assert any('(42,): deadlock, trying again (1/3)' in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------------------------------------------
# remove_old_community_content survives a deadlock


def _old_post_in_a_retention_community():
    instance = make_instance('peer.example')
    user = make_user(instance, 'reader', local=True)
    community = make_community()
    post = make_post(community, user, 'https://peer.example/p/1')
    community.content_retention = 7
    post.posted_at = utcnow() - timedelta(days=8)
    db.session.commit()
    return community, post


def test_the_retention_sweep_deletes_the_post_after_a_deadlock(db_session, monkeypatch, sleeps):
    """The live failure: the first `delete_post` loses a deadlock. The sweep now retries it and finishes."""
    community, post = _old_post_in_a_retention_community()
    post_count = community.post_count
    real_delete_post = maintenance.delete_post
    attempts = []

    def delete_post(*args):
        attempts.append(args[0])
        if len(attempts) == 1:
            raise _deadlock()
        return real_delete_post(*args)

    monkeypatch.setattr(maintenance, 'delete_post', delete_post)

    remove_old_community_content()   # raised OperationalError before the fix

    assert attempts == [post.id, post.id]
    db.session.expire_all()
    assert db.session.get(Post, post.id).deleted
    assert db.session.get(Community, community.id).post_count == post_count - 1   # counted once, not twice
    assert sleeps == [1]


def test_the_retention_sweep_still_fails_on_an_error_that_is_not_a_deadlock(db_session, monkeypatch, sleeps):
    _, post = _old_post_in_a_retention_community()

    def delete_post(*args):
        raise _other_operational_error()

    monkeypatch.setattr(maintenance, 'delete_post', delete_post)

    with pytest.raises(OperationalError):
        remove_old_community_content()
    db.session.expire_all()
    assert not db.session.get(Post, post.id).deleted
    assert sleeps == []
