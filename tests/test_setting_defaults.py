"""`get_setting(name, default)` returns the caller's default when the setting has no value, so on an instance that never
saved it, two callers with different defaults are two behaviours for one setting. A per-domain setting
(SETTING_COLUMNS in app/models.py) starts with a value of its own instead.

The first tests compare the defaults of the calls in app/ that name their setting literally. The class then follows one
per-domain setting, `captcha_enabled`, that nobody has saved: an admin page pre-filled with the wrong default would show
the captcha as off, and saving the page for any other reason would turn it off.
"""
import ast
import pathlib
from collections import defaultdict

import pytest
from flask import g

from app import db
from app.models import Settings, Site
from app.utils import get_setting

# For the behavioural class; the tests over the source need no database.
pytestmark = pytest.mark.usefixtures('site')

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Names whose callers differ only between a falsy literal and an omitted default, where every consumer treats the two
# the same way. Read the consumers before adding one.
BENIGN_DISAGREEMENTS = {
    'use_allowlist',            # None is falsy; every consumer is a boolean test
    'admin_ids',                # request_hooks tests `is None` and computes it itself
    'actor_blocked_words',      # consumer opens `if blocked_words and ...`
    'actor_bio_blocked_words',  # the same
    'announcement_html',        # rendered only when truthy; its default is a nested get_setting
}


def _get_setting_calls():
    """{name: [(file, line, default_source)]} for every literal-named call in app/."""
    calls = defaultdict(list)
    for path in sorted((ROOT / 'app').glob('**/*.py')):
        rel = str(path.relative_to(ROOT))
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == 'get_setting'):
                continue
            if not node.args or not isinstance(node.args[0], ast.Constant):
                continue
            default = ast.unparse(node.args[1]) if len(node.args) > 1 else '<omitted>'
            calls[node.args[0].value].append((rel, node.lineno, default))
    return calls


def test_no_setting_has_callers_whose_defaults_disagree():
    """The allowlist is by name, not by "one of them is falsy", which would let `True` against `''` pass."""
    calls = _get_setting_calls()
    disagreeing = {name for name, sites in calls.items()
                   if len({default for _, _, default in sites}) > 1}

    assert disagreeing - BENIGN_DISAGREEMENTS == set()


def test_the_allowlist_holds_no_name_that_has_stopped_disagreeing():
    """A stale entry would hide a fresh disagreement on that name."""
    calls = _get_setting_calls()
    still_disagreeing = {name for name, sites in calls.items()
                         if len({default for _, _, default in sites}) > 1}

    assert BENIGN_DISAGREEMENTS - still_disagreeing == set()


def test_every_allowlisted_name_differs_only_by_an_omitted_default():
    """Two callers that pass two different literals do not belong in the allowlist."""
    calls = _get_setting_calls()
    for name in sorted(BENIGN_DISAGREEMENTS):
        defaults = {default for _, _, default in calls[name]}
        literals = defaults - {'<omitted>'}
        assert '<omitted>' in defaults, name
        assert all(literal in ("False", "''", '[]', "get_setting('announcement')")
                   for literal in literals), (name, literals)


def test_the_captcha_setting_reads_the_same_default_everywhere():
    """One reader, `app.utils.captcha_enabled`, which every caller goes through: the captcha is required until an admin
    turns it off."""
    calls = _get_setting_calls()
    defaults = {default for _, _, default in calls['captcha_enabled']}

    assert defaults == {'True'}
    assert calls['captcha_enabled'] == [('app/utils.py', calls['captcha_enabled'][0][1], 'True')]


@pytest.fixture
def env(app, api_baseline):
    """A signed-in client for user 1, whom the admin decorators accept on every request. A permission granted in the
    fixture would be lost on a test's second request, whose refusal looks like a validation failure.
    """
    from types import SimpleNamespace

    g.admin_ids = [api_baseline.user1.id]
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(api_baseline.user1.id)
        session['_fresh'] = True

    # One token for the whole test: a second generate_csrf in a fresh request context raises KeyError
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf
    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw

    return SimpleNamespace(app=app, client=client, admin=api_baseline.user1,
                           token=token)


def _misc_form(env):
    """The form GET /admin/misc renders."""
    from unittest.mock import patch
    captured = {}

    def fake_render(template, **kwargs):
        captured.update(kwargs)
        return 'rendered'

    with patch('app.admin.routes.render_template', side_effect=fake_render):
        response = env.client.get('/admin/misc')
    assert response.status_code == 200
    return captured['form']


class TestOnAnInstanceThatHasNeverSavedTheSetting:
    """`captcha_enabled` with no row, and what saving the Misc page does to it."""

    def test_there_is_no_row_at_all(self, env):
        """The premise: if a migration ever seeds this row, the defaults stop being the behaviour."""
        assert Settings.query.filter_by(name='captcha_enabled').count() == 0

    def test_the_captcha_is_required(self, env):
        """The form deletes the field when the setting is off. Checked in `_fields`, because the class still has the
        attribute after the delete, so `hasattr` is always true."""
        from app.auth.forms import RegistrationForm

        with env.app.test_request_context('/'):
            assert 'captcha' in RegistrationForm()._fields

    def test_the_admin_page_says_the_same(self, env):
        assert _misc_form(env).captcha_enabled.data is True

    def test_the_lemmy_site_document_says_the_same(self, env):
        document = env.app.test_client().get('/api/v3/site').get_json()
        assert document['site_view']['local_site']['captcha_enabled'] is True

    def test_saving_the_page_unchanged_leaves_the_captcha_on(self, env):
        """The box is posted back as it was rendered, and the captcha must survive."""
        from app.auth.forms import RegistrationForm
        form = _misc_form(env)
        assert form.captcha_enabled.data is True

        _save_misc(env, captcha_enabled='y')

        assert get_setting('captcha_enabled', True) is True
        with env.app.test_request_context('/'):
            assert 'captcha' in RegistrationForm()._fields

    def test_an_admin_can_still_turn_it_off_on_purpose(self, env):
        """Control: a page that ignored the box would pass every test above."""
        from app.auth.forms import RegistrationForm

        _save_misc(env, captcha_enabled=None)

        assert get_setting('captcha_enabled', True) is False
        with env.app.test_request_context('/'):
            assert 'captcha' not in RegistrationForm()._fields

    def test_turning_it_off_and_back_on_round_trips(self, env):
        _save_misc(env, captcha_enabled=None)
        assert _misc_form(env).captcha_enabled.data is False

        _save_misc(env, captcha_enabled='y')

        assert _misc_form(env).captcha_enabled.data is True
        assert get_setting('captcha_enabled', False) is True


def _save_misc(env, **overrides):
    """POST /admin/misc as an admin pressing Save would: every field as the GET rendered it, but for `overrides`, where
    None leaves the field out.
    """
    form = _misc_form(env)
    # `language_id` is required. `default_theme` is pre-filled '' when the site has none, which is not one of its
    # choices: a browser would post the first option, `piefed`.
    from app.models import Language
    english = Language.query.filter(Language.code == 'en').first()
    if english is None:
        english = Language(code='en', name='English')
        db.session.add(english)
        db.session.commit()

    data = {'csrf_token': env.token, 'language_id': str(english.id),
            'default_theme': 'piefed'}
    for field in form:
        if field.name in ('csrf_token', 'submit', 'language_id', 'default_theme'):
            continue
        value = field.data
        if isinstance(value, bool):
            if value:
                data[field.name] = 'y'
        elif value is None:
            continue
        else:
            data[field.name] = str(value)
    for name, value in overrides.items():
        if value is None:
            data.pop(name, None)
        else:
            data[name] = value
    from unittest.mock import patch
    captured = {}

    def fake_render(template, **kwargs):
        captured.update(kwargs)
        return 'rendered'

    # The page answers 200 whether it saved or refused, so only the form's errors tell the two apart
    with patch('app.admin.routes.render_template', side_effect=fake_render):
        response = env.client.post('/admin/misc', data=data)
    assert response.status_code == 200
    saved = captured.get('form')
    assert saved is not None and saved.errors == {}, \
        f'save was refused: {saved.errors if saved is not None else "no render"}'
    return response
