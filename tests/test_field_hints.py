"""Hints written after a field are tied to it (WCAG 1.3.1).

Templates put many hints below `render_field` as `<p class="small field_hint">` (or `<small>`): the input is drawn
before the hint exists, so the form macro cannot name it. form_errors.js's linkFieldHints does, by the rule its
`controlsBefore` follows: skip the hints before this one; the element before is the field's control, or holds the
controls of exactly one field (a radio group's buttons share a name). This file runs that rule over real pages, so a
template that breaks the shape fails here rather than leaving a hint unnamed.
"""
import pytest
from bs4 import BeautifulSoup

from tests.conftest import forget_login
from tests.test_settings_sections import member  # noqa: F401 (fixture)

pytestmark = pytest.mark.usefixtures('site')

CONTROLS = ('input', 'select', 'textarea')


def is_control(element):
    return element.name in CONTROLS and not (element.name == 'input' and element.get('type') == 'hidden')


def controls_before(hint):
    """The controls `hint` belongs to, by the rule of form_errors.js's `controlsBefore`; none when it follows no one
    field.
    """
    element = hint.find_previous_sibling()
    while element is not None and 'field_hint' in (element.get('class') or []):
        element = element.find_previous_sibling()
    if element is None:
        return []
    if is_control(element):
        return [element]
    controls = [found for found in element.find_all(CONTROLS) if is_control(found)]
    return controls if len({control.get('name') for control in controls}) == 1 else []


def unnamed_hints(html):
    soup = BeautifulSoup(html, 'html.parser')
    return [hint.get_text(' ', strip=True) for hint in soup.select('.field_hint') if not controls_before(hint)]


def hint_count(html):
    return len(BeautifulSoup(html, 'html.parser').select('.field_hint'))


def test_the_rule_matches_the_script():
    html = '''<div><div class="mb-3"><label>A</label><input name="a" id="a"></div><p class="field_hint">one</p>
              <p class="field_hint">two</p><select name="b"></select><small class="field_hint">three</small>
              <p class="field_hint">lone</p></div>'''
    soup = BeautifulSoup(html, 'html.parser')
    hints = soup.select('.field_hint')
    assert [[c['name'] for c in controls_before(hint)] for hint in hints] == [['a'], ['a'], ['b'], ['b']]
    several = BeautifulSoup('<div><div><input name="a"><input name="b"></div><p class="field_hint">x</p></div>'
                            '<p class="field_hint">first</p>', 'html.parser')
    assert unnamed_hints(str(several)) == ['x', 'first']


@pytest.fixture
def admin(app, db_session):
    """A client signed in as an administrator who may open the settings pages."""
    from tests.test_admin_routes_entry import _language, _seed, _settings_admin, login
    instance, _ordinary = _seed()
    user = _settings_admin(instance)
    _language()
    forget_login()
    client = app.test_client()
    login(client, user)
    return client


@pytest.mark.parametrize('path', ['/admin/misc', '/admin/site'])
def test_every_hint_on_the_admin_settings_pages_follows_one_field(admin, path):
    html = admin.get(path).get_data(as_text=True)
    assert hint_count(html) >= 5
    assert unnamed_hints(html) == []


def test_every_hint_on_the_settings_page_follows_one_field(member):  # noqa: F811 (the fixture)
    from tests.test_admin_routes_entry import _language
    client, _user = member
    _language()   # read_languages draws no checkbox, and its hint has no field, while there is no language
    html = client.get('/user/settings').get_data(as_text=True)
    assert hint_count(html) >= 5
    assert unnamed_hints(html) == []


def test_the_page_loads_the_script(admin):
    assert 'js/form_errors.js' in admin.get('/admin/misc').get_data(as_text=True)
