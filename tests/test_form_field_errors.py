"""Form errors and hints are tied to their fields (WCAG 3.3.1 and 1.3.1), so a screen reader says which input is wrong.

The app shadows Bootstrap-Flask's form template (app/templates/bootstrap5/form.html) with one change: an input carries
aria-invalid="true" and aria-describedby naming its error list, or aria-describedby naming its hint. The last test
checks that the file is otherwise the installed release's own. form_errors.js focuses the first invalid field.
"""
import re
from pathlib import Path

import flask_bootstrap
import pytest
from flask import render_template_string
from flask_wtf import FlaskForm
from wtforms import BooleanField, RadioField, StringField
from wtforms.validators import DataRequired

from app.form_choices import select_choices
from tests.conftest import forget_login

pytestmark = pytest.mark.usefixtures('site')

OURS = Path(__file__).resolve().parent.parent / 'app' / 'templates' / 'bootstrap5' / 'form.html'
SHIPPED = Path(flask_bootstrap.__file__).parent / 'templates' / 'bootstrap5' / 'form.html'


class Sample(FlaskForm):
    """One field of each kind the template draws in its own way, most of them with a hint."""
    name = StringField('Name', validators=[DataRequired()], description='What people call you')
    plain = StringField('Plain')
    agree = BooleanField('Agree', description='Tick to agree')
    choice = RadioField('Choice', choices=select_choices([('a', 'A'), ('b', 'B')]), description='Pick one')


def _render(app, source, errors=None, **context):
    """`source` rendered with the form macros in scope and a Sample as `form`, whose fields carry `errors`."""
    with app.test_request_context():
        form = Sample(meta={'csrf': False})
        for name, messages in (errors or {}).items():
            form[name].errors = list(messages)
        return render_template_string("{% from 'bootstrap5/form.html' import render_field, render_form %}" + source,
                                      form=form, **context)


def _tag(html, name):
    """The first input named `name`."""
    return re.search(rf'<input[^>]*name="{name}"[^>]*>', html).group(0)


def test_the_app_template_is_the_one_used(app):
    assert Path(app.jinja_env.get_template('bootstrap5/form.html').filename).resolve() == OURS


def test_an_error_is_named_by_its_input(app):
    html = _render(app, '{{ render_field(form.name) }}', {'name': ['This field is required.', 'And short.']})
    tag = _tag(html, 'name')
    assert 'aria-invalid="true"' in tag and 'aria-describedby="name-error"' in tag
    errors = re.search(r'<div id="name-error">(.*?)</div>\s*</div>', html, re.S).group(1)
    assert 'This field is required.' in errors and 'And short.' in errors
    assert 'What people call you' not in html  # an error replaces the hint


def test_a_hint_is_named_by_its_input(app):
    html = _render(app, '{{ render_field(form.name) }}')
    tag = _tag(html, 'name')
    assert 'aria-describedby="name-hint"' in tag and 'aria-invalid' not in tag
    assert re.search(r'<small class="form-text text-body-secondary" id="name-hint">What people call you</small>', html)


def test_a_field_with_neither_names_nothing(app):
    tag = _tag(_render(app, '{{ render_field(form.plain) }}'), 'plain')
    assert 'aria-describedby' not in tag and 'aria-invalid' not in tag


def test_a_checkbox_too(app):
    html = _render(app, '{{ render_field(form.agree) }}')
    assert 'aria-describedby="agree-hint"' in _tag(html, 'agree') and 'id="agree-hint"' in html
    html = _render(app, '{{ render_field(form.agree) }}', {'agree': ['You must agree.']})
    assert 'aria-invalid="true"' in _tag(html, 'agree')
    assert re.search(r'<div id="agree-error">\s*<div class="invalid-feedback d-block">You must agree.</div>', html)


def test_a_radio_group_names_its_error_and_hint(app):
    html = _render(app, '{{ render_field(form.choice) }}')
    radios = re.findall(r'<input[^>]*name="choice"[^>]*>', html)
    assert 'id="choice-hint"' in html and len(radios) == 2
    assert all('aria-describedby="choice-hint"' in radio and 'aria-invalid' not in radio for radio in radios)
    html = _render(app, '{{ render_field(form.choice) }}', {'choice': ['Pick one.']})
    radios = re.findall(r'<input[^>]*name="choice"[^>]*>', html)
    assert 'id="choice-error"' in html
    assert all('aria-describedby="choice-error"' in radio and 'aria-invalid="true"' in radio for radio in radios)


def test_a_radio_group_with_neither_names_nothing(app):
    class Bare(Sample):
        bare = RadioField('Bare', choices=select_choices([('x', 'X')]))
    with app.test_request_context():
        html = render_template_string("{% from 'bootstrap5/form.html' import render_field %}{{ render_field(f.bare) }}",
                                      f=Bare(meta={'csrf': False}))
    radio = re.search(r'<input[^>]*name="bare"[^>]*>', html).group(0)
    assert 'aria-describedby' not in radio and 'aria-invalid' not in radio


def test_the_horizontal_layout(app):
    html = _render(app, "{{ render_field(form.name, form_type='horizontal') }}", {'name': ['Required.']})
    assert 'aria-describedby="name-error"' in _tag(html, 'name')
    assert re.search(r'<div id="name-error">.*?Required\.', html, re.S)
    html = _render(app, "{{ render_field(form.name, form_type='horizontal') }}")
    assert 'aria-describedby="name-hint"' in _tag(html, 'name') and 'id="name-hint"' in html


def test_the_inline_layout_shows_no_message_so_names_none(app):
    html = _render(app, "{{ render_field(form.name, form_type='inline') }}", {'name': ['Required.']})
    tag = _tag(html, 'name')
    assert 'aria-invalid="true"' in tag and 'aria-describedby' not in tag and 'Required.' not in html
    assert 'aria-describedby' not in _tag(_render(app, "{{ render_field(form.name, form_type='inline') }}"), 'name')


def test_a_button_names_no_message(app):
    from wtforms import SubmitField

    class WithButton(FlaskForm):
        go = SubmitField('Go', description='Sends it')

    with app.test_request_context():
        html = render_template_string("{% from 'bootstrap5/form.html' import render_field %}{{ render_field(f.go) }}",
                                      f=WithButton(meta={'csrf': False}))
    assert 'aria-describedby' not in html


def test_render_form_draws_each_field_the_same_way(app):
    html = _render(app, '{{ render_form(form) }}', {'name': ['Required.']})
    assert 'aria-invalid="true"' in _tag(html, 'name') and 'aria-describedby="agree-hint"' in _tag(html, 'agree')


def test_a_render_kw_attribute_is_kept(app):
    with app.test_request_context():
        form = Sample(meta={'csrf': False})
        form.name.render_kw = {'placeholder': 'Your name'}
        html = render_template_string("{% from 'bootstrap5/form.html' import render_field %}{{ render_field(f) }}",
                                      f=form.name)
    tag = _tag(html, 'name')
    assert 'placeholder="Your name"' in tag and 'aria-describedby="name-hint"' in tag


def test_a_real_form_back_with_errors(app, db_session, monkeypatch):
    """The login form, sent empty: each required input says it is invalid and names its message."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the page renders form.csrf_token
    forget_login()
    html = app.test_client().post('/auth/login', data={}).get_data(as_text=True)
    tags = re.findall(r'<input[^>]*aria-invalid="true"[^>]*>', html)
    assert tags
    for tag in tags:
        error_id = re.search(r'aria-describedby="([^"]+)"', tag).group(1)
        assert f'<div id="{error_id}">' in html
    assert 'js/form_errors.js' in html


def test_the_file_is_otherwise_the_release_it_shadows():
    """Take out the marked changes and what is left is Bootstrap-Flask's file: an upgrade is a diff against it."""
    ours = OURS.read_text()
    ours = re.sub(r'\{#  Bootstrap-Flask 2\.6\.0.*?#\}\n', '', ours, count=1, flags=re.S)
    ours = re.sub(r'\n    \{#- usability A9.*?\{#- end of usability A9 #\}\n', '', ours, count=1, flags=re.S)
    ours = re.sub(r'[ ]*<div id="\{\{ error_id \}\}">\n', '', ours)
    ours = re.sub(r'\n[ ]*</div>(?=\n[ ]*\{%- elif field\.description)', '', ours)
    ours = ours.replace(' id="{{ hint_id }}"', '')
    ours = ours.replace(', **radio_kwargs', '')
    assert ours == SHIPPED.read_text()
