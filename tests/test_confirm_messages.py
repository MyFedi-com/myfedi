"""A confirmation says what is about to happen. An element whose class attribute in a template holds `confirm_first`
carries a `data-confirm` naming the thing ("Delete the emoji :wave:? This cannot be undone."), because people click
through a generic "Are you sure?". The generic text stays only as the script's fallback.
"""
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures('site')

TEMPLATES = Path(__file__).resolve().parent.parent / 'app' / 'templates'
TAG = re.compile(r'<(a|button|input)\b((?:[^>{]|\{\{.*?\}\}|\{%.*?%\})*?)>', re.S)
CONFIRM = re.compile(r'''class=(["'])(?:\{\{.*?\}\}|\{%.*?%\}|(?!\1).)*?\bconfirm_first\b''', re.S)


def confirm_tags():
    """Each `confirm_first` element in the templates, as its file, line and attributes."""
    for path in sorted(TEMPLATES.rglob('*.html')):
        text = path.read_text()
        for match in TAG.finditer(text):
            if CONFIRM.search(match.group(2)):
                yield path, text.count('\n', 0, match.start()) + 1, match.group(2)


def test_every_confirmation_names_what_it_does():
    tags = list(confirm_tags())
    assert len(tags) >= 57
    generic = [f'{path.relative_to(TEMPLATES)}:{line}' for path, line, attrs in tags if 'data-confirm=' not in attrs]
    assert generic == []


def test_no_element_has_two_class_attributes():
    """The browser drops a second class attribute, and `confirm_first` with it if it is there."""
    doubled = [f'{path.relative_to(TEMPLATES)}:{line}' for path in sorted(TEMPLATES.rglob('*.html'))
               for match in TAG.finditer(path.read_text())
               if len(re.findall(r'\sclass=', match.group(2))) > 1
               for line in [path.read_text().count('\n', 0, match.start()) + 1]]
    assert doubled == []


def test_each_template_with_a_message_still_compiles(app):
    for path in sorted({path for path, _line, attrs in confirm_tags()}):
        app.jinja_env.get_template(str(path.relative_to(TEMPLATES)))


def test_a_message_names_its_thing_and_is_escaped(app, db_session):
    """The delete link of the emoji list names the emoji, with any HTML in the name escaped."""
    from flask import render_template_string
    from types import SimpleNamespace
    source = (TEMPLATES / 'admin' / 'emoji.html').read_text()
    tag = re.search(r'<a[^>]*admin_emoji_delete[^>]*>', source).group(0)
    with app.test_request_context():
        html = render_template_string(tag, emoji=SimpleNamespace(id=7, token='<b>:wave:</b>'))
    assert 'data-confirm="Delete the emoji &lt;b&gt;:wave:&lt;/b&gt;? This cannot be undone."' in html
