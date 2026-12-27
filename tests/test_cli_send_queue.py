"""`flask send-queue` (app/cli.py), run every minute by send_queue.sh. Under a Redis lock it checks Redis memory, sends
the queued deliveries that are due, then runs the rest of the minute's work: scheduled posts, sweeps, batched
activities, reminders, admin messages and RSS.

A Redis that is too full pauses federation both ways for 600 s.
"""
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import redis
from flask import current_app

from app import cli, db
from app.models import CronJobLog, SendQueue, utcnow

# The later steps that can be patched by name. publish_scheduled_posts, send_batched_activities and reminders are
# closures inside register(), so they run for real, over empty tables.
STEPS = ('requeue_stuck_media', 'sweep_crossposts', 'atproto_identity_sweep', 'atproto_poll_due',
         'dispatch_due_messages')


@pytest.fixture
def queue(app, db_session, monkeypatch):
    """send-queue with its network and its later steps recorded instead of run."""
    ran, sent = [], []
    for step in STEPS:
        monkeypatch.setattr(f'app.cli.{step}', lambda step=step: ran.append(step))
    monkeypatch.setattr('app.cli.remove_expired_grants', lambda: ran.append('remove_expired_grants'))
    monkeypatch.setattr('app.cli.plugins.fire_hook', lambda name: ran.append(name))
    monkeypatch.setattr('app.cli.sleep', lambda seconds: ran.append('sleep'))
    monkeypatch.setattr('app.cli.send_post_request',
                        lambda url, payload, key, actor, retries=0: sent.append((url, payload, actor, retries)))
    online = {'live.example': True, 'down.example': False, 'gone.example': False}
    monkeypatch.setattr('app.cli.instance_online', lambda domain: online[domain])
    monkeypatch.setattr('app.cli.instance_gone_forever', lambda domain: domain == 'gone.example')
    client = MagicMock()
    client.memory_stats.return_value = {'total.allocated': 1000}
    monkeypatch.setattr('app.cli.app_pkg.redis_client', client)
    monkeypatch.setitem(app.config, 'REDIS_MEMORY_LIMIT', 200000000)
    monkeypatch.setitem(app.config, 'RSS_FEEDS', False)
    cli.register(app)
    return SimpleNamespace(ran=ran, sent=sent, redis=client)


def queued(domain, *, due=True, retries=0, max_retries=40):
    """Queue one delivery to `domain` and return its id."""
    row = SendQueue(destination_domain=domain, destination=f'https://{domain}/inbox', actor='https://piefed.example/u/a',
                    private_key='key', payload=json.dumps({'type': 'Create', 'id': f'https://piefed.example/{domain}'}),
                    retries=retries, max_retries=max_retries,
                    send_after=utcnow() - timedelta(minutes=1) if due else utcnow() + timedelta(minutes=5))
    db.session.add(row)
    db.session.commit()
    return row.id


def run(app):
    result = app.test_cli_runner().invoke(args=['send-queue'])
    db.session.expire_all()
    return result


def left():
    """The domains still queued, with `:later` on those not yet due."""
    return sorted(row.destination_domain + (':later' if row.send_after > utcnow() else '')
                  for row in SendQueue.query.all())


def test_due_deliveries_go_to_live_instances_and_are_dropped_for_gone_ones(app, queue):
    """A sent delivery is removed at once, because send_post_request queues a failure again itself. One to an instance
    that is merely down waits for a later minute.
    """
    queued('live.example', retries=2)
    queued('gone.example')
    queued('down.example')
    queued('live.example', due=False)

    result = run(app)

    assert result.exit_code == 0, (result.output, result.exception)
    assert queue.sent == [('https://live.example/inbox', {'type': 'Create', 'id': 'https://piefed.example/live.example'},
                           'https://piefed.example/u/a', 3)]
    assert left() == ['down.example', 'live.example:later']
    assert CronJobLog.query.filter_by(name='send_queue').count() == 1


def test_a_delivery_out_of_retries_is_dropped_unsent(app, queue):
    queued('live.example', retries=41, max_retries=40)
    queued('live.example', retries=40, max_retries=40)   # the last try still goes

    run(app)

    assert [retries for *_, retries in queue.sent] == [41]
    assert left() == []


def test_the_minute_runs_every_step_in_order_and_lifts_any_pause(app, queue):
    run(app)

    queue.redis.set.assert_called_once_with('pause_federation', '0', ex=600)
    assert queue.ran == ['remove_expired_grants', 'sleep', *STEPS, 'cron_often']


def test_a_full_redis_pauses_federation_and_sends_nothing(app, queue, capsys):
    """Inbound federation reads pause_federation too. A stopped run must not be logged as a completed one."""
    queue.redis.memory_stats.return_value = {'total.allocated': 200000001}
    queued('live.example')

    result = run(app)

    assert result.exit_code == 0
    assert 'Redis memory is quite full' in result.output
    queue.redis.set.assert_called_once_with('pause_federation', '1', ex=600)
    assert queue.sent == [] and left() == ['live.example']
    assert queue.ran == ['remove_expired_grants']
    assert CronJobLog.query.filter_by(name='send_queue').count() == 0


def test_redis_exactly_at_the_limit_is_not_full(app, queue):
    queue.redis.memory_stats.return_value = {'total.allocated': 200000000}

    run(app)

    queue.redis.set.assert_called_once_with('pause_federation', '0', ex=600)


def test_a_memory_limit_of_minus_one_turns_the_guard_off(app, queue, monkeypatch):
    monkeypatch.setitem(current_app.config, 'REDIS_MEMORY_LIMIT', -1)
    queue.redis.memory_stats.return_value = {'total.allocated': 10 ** 12}

    run(app)

    queue.redis.memory_stats.assert_not_called()
    queue.redis.set.assert_called_once_with('pause_federation', '0', ex=600)
    assert 'dispatch_due_messages' in queue.ran


def test_memory_stats_that_cannot_be_read_do_not_stop_the_run(app, queue):
    """Recent Redis versions break redis-py's memory_stats()."""
    queue.redis.memory_stats.side_effect = redis.exceptions.ResponseError('unknown subcommand')
    queued('live.example')

    run(app)

    assert len(queue.sent) == 1 and 'dispatch_due_messages' in queue.ran


def test_a_run_already_holding_the_lock_makes_this_one_stop(app, queue):
    queue.redis.lock.return_value.__enter__.side_effect = redis.exceptions.LockError('Unable to acquire lock')
    queued('live.example')

    result = run(app)

    assert result.exit_code == 0
    assert 'Send queue is still running' in result.output
    queue.redis.lock.assert_called_once_with('lock:send-queue', timeout=300, blocking_timeout=1)
    assert queue.sent == [] and queue.ran == [] and left() == ['live.example']
    assert CronJobLog.query.filter_by(name='send_queue').count() == 0


def test_an_error_in_a_step_fails_the_run_and_is_rolled_back(app, queue, monkeypatch):
    """The error is raised again so that cron sees the failure."""
    def broken():
        raise RuntimeError('batch table missing')
    monkeypatch.setattr('app.cli.dispatch_due_messages', broken)

    result = run(app)

    assert isinstance(result.exception, RuntimeError)
    assert 'Could not connect to redis or other error occurred' in result.output
    assert CronJobLog.query.filter_by(name='send_queue').count() == 0


def test_debug_mode_skips_the_random_start_delay(app, queue, monkeypatch):
    monkeypatch.setitem(current_app.config, 'DEBUG', True)

    run(app)

    assert 'sleep' not in queue.ran
