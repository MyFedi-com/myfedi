"""A member can turn off single-key keyboard shortcuts, as WCAG 2.1.4 asks. Speech input types words as letters, and a
stray key can vote.

When they are off the page has `data-shortcuts="off"` on <body>, which scripts.js reads. Ctrl + Enter needs a modifier
key and keeps working.
"""
import importlib.util
import re
from pathlib import Path

import pytest
from sqlalchemy import inspect

from app import db
from app.models import Site, User
from tests.conftest import forget_login
from tests.factories import make_instance, make_user
from tests.test_user_settings import csrf, settings_payload

MIGRATION = Path(__file__).resolve().parent.parent / 'migrations' / 'versions' / \
    'a5c1e7f3b902_user_keyboard_shortcuts.py'
SCRIPTS = Path(__file__).resolve().parent.parent / 'app' / 'static' / 'js' / 'scripts.js'

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def member(app, db_session):
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = make_instance('test.piefed.local', software='piefed')
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1
    return make_user(local, 'typist', local=True)


def _client(app, user=None):
    forget_login()   # flask-login caches current_user in the session-wide app context
    client = app.test_client()
    if user is not None:
        with client.session_transaction() as session:
            session['_user_id'] = str(user.id)
            session['_fresh'] = True
    return client


def _body_tag(html):
    return re.search(r'<body[^>]*>', html).group(0)


def test_shortcuts_are_on_by_default(app, member):
    assert member.keyboard_shortcuts is True
    html = _client(app, member).get('/keyboard_shortcuts').get_data(as_text=True)
    assert 'data-shortcuts' not in _body_tag(html)


def test_the_settings_page_offers_the_switch_ticked(app, member, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the page renders form.csrf_token
    html = _client(app, member).get('/user/settings').get_data(as_text=True)
    box = re.search(r'<input[^>]*name="keyboard_shortcuts"[^>]*>', html).group(0)
    assert 'checked' in box
    assert 'Single-key keyboard shortcuts' in html
    assert 'Ctrl + Enter still sends what you are writing.' in html


@pytest.mark.parametrize('ticked, stored', [(None, False), ('y', True)])
def test_saving_the_settings_stores_the_choice(app, member, monkeypatch, ticked, stored):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    client = _client(app, member)
    token = csrf(app, client)
    overrides = {} if ticked is None else {'keyboard_shortcuts': ticked}

    response = client.post('/user/settings', data=settings_payload(token, **overrides))

    assert response.status_code == 302
    db.session.expire_all()
    assert db.session.get(User, member.id).keyboard_shortcuts is stored


def test_turned_off_the_page_says_so_to_the_script(app, member):
    member.keyboard_shortcuts = False
    db.session.commit()

    html = _client(app, member).get('/keyboard_shortcuts').get_data(as_text=True)

    assert 'data-shortcuts="off"' in _body_tag(html)
    assert 'You have turned off the single-key shortcuts' in html
    assert 'href="/user/settings"' in html


def test_the_shortcut_list_tells_members_where_to_turn_them_off(app, member):
    html = _client(app, member).get('/keyboard_shortcuts').get_data(as_text=True)
    assert 'you can turn off the single-key shortcuts' in html
    assert 'href="/user/settings"' in html


def test_visitors_keep_the_shortcuts_and_see_no_settings_link(app, member):
    html = _client(app).get('/keyboard_shortcuts').get_data(as_text=True)
    assert 'data-shortcuts' not in _body_tag(html)
    assert 'single-key shortcuts' not in html


def test_the_script_checks_the_switch_and_skips_typing_targets():
    """Reads the source of scripts.js: every single-key shortcut must be behind this check."""
    source = SCRIPTS.read_text()
    gate = re.search(r'function singleKeyShortcutsAllowed\(\) \{(.*?)\n\}', source, re.S).group(1)
    assert "document.body.dataset.shortcuts === 'off'" in gate
    assert "['INPUT', 'TEXTAREA', 'SELECT']" in gate
    assert 'isContentEditable' in gate
    handler = source[source.index('function setupKeyboardShortcuts()'):]
    assert handler.index('if (singleKeyShortcutsAllowed())') < handler.index("event.key === 'a'")
    # the modifier shortcut is outside the gate
    assert handler.index('if (singleKeyShortcutsAllowed())') < handler.index('Ctrl + Enter')


def _migration():
    spec = importlib.util.spec_from_file_location('user_keyboard_shortcuts_migration', MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_revision_chain():
    migration = _migration()
    assert (migration.revision, migration.down_revision) == ('a5c1e7f3b902', 'f2b7c9d4e1a6')


def test_the_column_is_required_and_on(app, db_session):
    with db.engine.connect() as connection:
        columns = {found['name']: found for found in inspect(connection).get_columns('user')}
    column = columns['keyboard_shortcuts']
    assert column['nullable'] is False
    assert column['default'] == 'true'
