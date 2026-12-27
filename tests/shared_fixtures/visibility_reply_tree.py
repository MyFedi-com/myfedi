"""Shared fixture: CSRF protection turned on, which the post page needs in order to render."""
import pytest


@pytest.fixture
def visibility_reply_tree_csrf_on(app, monkeypatch):
    # the post page renders form.csrf_token(), which does not exist while CSRF is off
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
