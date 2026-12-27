"""The suite's no-trace check (conftest._app_tests_leave_no_trace) reads the database whether or not an app context is
active. A module that overrides `app` with one that pushes none (test_post_slug) must not depend on an earlier test in
the same worker having left a context active.
"""
import contextvars
from contextlib import nullcontext

from flask import has_app_context

from app import db
from tests.conftest import _app_context_for, _row_counts


def _with_no_app_context(function):
    """`function()` in a fresh context, where no app context is active whatever ran before."""
    return contextvars.Context().run(function)


def test_with_no_active_context_it_pushes_the_apps_own(app):
    def check():
        assert not has_app_context()
        with _app_context_for(app):
            assert has_app_context()
            counts = _row_counts(db)
        assert not has_app_context()
        return counts

    assert 'post' in _with_no_app_context(check)


def test_with_an_active_context_it_keeps_it_so_the_tests_session_is_the_one_rolled_back(app):
    with app.app_context():
        session = db.session()
        context = _app_context_for(app)
        assert isinstance(context, nullcontext)
        with context:
            assert db.session() is session
