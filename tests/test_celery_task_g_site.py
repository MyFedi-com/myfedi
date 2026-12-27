"""A Celery worker pushes one app context for its whole life, so `g` outlives each task. A `g.site` that one task
loaded from its own session is expired and detached when the next task reads it, which raises DetachedInstanceError;
the task_prerun handler drops it first.
"""
import pytest
from celery.signals import task_prerun
from flask import g
from sqlalchemy.orm.exc import DetachedInstanceError

from app.models import Site
from app.utils import get_task_session, site_language_id

pytestmark = pytest.mark.usefixtures('site')


def _site_left_by_an_earlier_task():
    """A Site as a finished task leaves it: expired by the commit and detached by the close."""
    session = get_task_session()
    site = session.get(Site, 1)
    session.commit()
    session.close()
    return site


def test_a_site_left_in_g_by_an_earlier_task_cannot_be_read(app):
    """The failure itself, so the next test is known to start from it."""
    with app.app_context():
        g.site = _site_left_by_an_earlier_task()
        with pytest.raises(DetachedInstanceError):
            g.site.blocked_phrases  # not site_language_id(), which reads the default domain's row


def test_each_task_starts_without_the_previous_tasks_site(app):
    with app.app_context():
        g.site = _site_left_by_an_earlier_task()

        task_prerun.send(sender=None, task_id='next-task', task=None, args=(), kwargs={})

        assert 'site' not in g
        site_language_id()


def test_a_task_run_eagerly_inside_a_request_keeps_the_requests_site(app):
    """An eager task runs inside its caller's context, whose g.site is live and still needed."""
    from app import celery

    @celery.task
    def _noop():
        return 'ran'

    with app.test_request_context():
        g.site = object()
        assert _noop.apply().get() == 'ran'
        assert 'site' in g


def test_a_task_outside_any_app_context_starts_without_error(monkeypatch):
    """With no app context there is no g to clear, so g must not be touched."""
    import app as app_package
    monkeypatch.setattr(app_package, 'has_app_context', lambda: False)

    class Untouchable:
        """A `g` that fails the test when read."""
        def pop(self, *args):
            raise AssertionError('g was read outside an app context')
    monkeypatch.setattr(app_package, 'g', Untouchable())

    assert app_package._forget_the_previous_tasks_site(task=None) is None
