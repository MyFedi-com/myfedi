"""`flask clean_up_old_activities` (app/cli.py), run by email_notifs.sh, deletes ActivityPubLog rows older than 3 days.
Admin -> Activities and the delivery checks read these rows, so a wrong comparison would either wipe recent ones or
never prune.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app import cli, db
from app.models import ActivityPubLog, CronJobLog
from tests.factories import make_activitypub_log

NOW = datetime(2027, 1, 15, 12, 0)


@pytest.fixture
def logs(app, db_session, monkeypatch):
    """With the clock stopped at NOW, a function that adds a log row of the given age."""
    monkeypatch.setattr('app.cli.utcnow', lambda naive=True: NOW if naive else NOW.replace(tzinfo=ZoneInfo('UTC')))
    cli.register(app)

    def at(name, age):
        row = make_activitypub_log(f'https://peer.example/activities/{name}')
        row.created_at = NOW - age
        db.session.commit()
    return at


def test_only_rows_older_than_three_days_are_deleted(app, logs):
    logs('old', timedelta(days=4))
    logs('just-over', timedelta(days=3, seconds=1))
    logs('exactly-three', timedelta(days=3))
    logs('recent', timedelta(days=1))
    logs('now', timedelta(0))

    result = app.test_cli_runner().invoke(args=['clean_up_old_activities'])

    assert result.exit_code == 0, result.exception
    db.session.expire_all()
    assert sorted(row.activity_id.rsplit('/', 1)[1] for row in ActivityPubLog.query.all()) == \
        ['exactly-three', 'now', 'recent']
    assert CronJobLog.query.filter_by(name='clean_up_old_activities').count() == 1


def test_a_failed_delete_is_rolled_back_and_fails_the_job(app, logs, monkeypatch):
    logs('old', timedelta(days=4))

    def refuse(*args, **kwargs):
        raise RuntimeError('database went away')  # raised while the query is built, inside the try
    monkeypatch.setattr('app.cli.timedelta', refuse)

    result = app.test_cli_runner().invoke(args=['clean_up_old_activities'])

    assert isinstance(result.exception, RuntimeError)
    db.session.expire_all()
    assert CronJobLog.query.filter_by(name='clean_up_old_activities').count() == 0
