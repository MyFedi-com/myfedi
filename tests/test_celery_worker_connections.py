"""A Celery worker builds the app in its main process and then forks its pool. A database connection opened while
building would be inherited by every child, and children sharing one socket fail with `lost synchronization with
server`, which loses the task.
"""
from celery.signals import worker_init, worker_process_init
from sqlalchemy import text

from app import db


def test_the_main_process_holds_no_database_connection_when_the_pool_forks(app):
    with app.app_context():
        db.session.execute(text('SELECT 1'))
        db.session.commit()
        assert db.engine.pool.checkedin() >= 1

        worker_init.send(sender=None)

        assert (db.engine.pool.checkedin(), db.engine.pool.checkedout()) == (0, 0)


def test_a_forked_child_discards_the_pooled_connections_it_inherited(app):
    """A child re-forked later (--max-tasks-per-child) comes from a main process that may have reconnected."""
    with app.app_context():
        db.session.execute(text('SELECT 1'))
        db.session.commit()
        assert db.engine.pool.checkedin() >= 1

        worker_process_init.send(sender=None)

        assert (db.engine.pool.checkedin(), db.engine.pool.checkedout()) == (0, 0)
