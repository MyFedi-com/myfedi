"""The content languages on the settings page get a search box (checklist_search.js).

The list holds every language the site knows, well over a hundred checkboxes. The script draws the chosen ones as
chips over a box that shows only the languages matching what is typed. The checkboxes stay the form's own: the list
carries the words the script shows, translated here, and the classes its box and button take in each interface, and
without scripts the plain list is shown as before.
"""
import pytest

from app import db
from app.models import Language
from tests.test_modern_ui import configure
from tests.test_modern_ui_pages import build_world, fetch, is_ported

pytestmark = pytest.mark.usefixtures('site')

WORDS = {
    'data-checklist-chosen': 'Chosen languages',
    'data-checklist-empty': 'None chosen, so you see every language.',
    'data-checklist-placeholder': 'Type a language name',
    'data-checklist-all': 'Show all languages',
    'data-checklist-fewer': 'Hide the list',
    'data-checklist-remove': 'Remove {name}',
    'data-checklist-added': '{name} added.',
    'data-checklist-removed': '{name} removed.',
    'data-checklist-none': 'No language matches.',
    'data-checklist-one': '1 language matches.',
    'data-checklist-many': '{n} languages match.',
}


@pytest.fixture
def world(app, db_session):
    world = build_world()
    for code, name in (('da', 'Danish'), ('en', 'English'), ('eo', 'Esperanto')):
        if not Language.query.filter_by(code=code).first():
            db.session.add(Language(code=code, name=name))
    db.session.commit()
    return world


def _list(soup):
    return soup.find('ul', id='read_languages')


def _scripts(soup):
    return [s['src'].split('?')[0] for s in soup.find_all('script', type='module')]


def test_the_modern_settings_list_carries_the_search_words(app, world):
    response, soup = fetch(app, '/user/settings', world['member'])
    assert response.status_code == 200 and is_ported(soup)
    languages = _list(soup)
    assert languages.has_attr('data-checklist-search')
    assert {name: languages[name] for name in WORDS} == WORDS
    assert languages['data-checklist-input-class'] == 'm-input'
    assert languages['data-checklist-button-class'] == 'm-button m-button-secondary'
    assert {box.parent.get_text(strip=True) for box in languages.find_all('input', type='checkbox')} >= {
        'Danish', 'English', 'Esperanto'}
    assert languages.find_parent('section')['id'] == 'feed'
    hint = soup.find(id='read_languages-hint')
    assert hint.get_text(strip=True).startswith('Only posts and replies in these selected languages')
    assert '/static/js/checklist_search.js' in _scripts(soup)
    assert soup.find('script', src=lambda v: v and 'checklist_search.js' in v)['nonce']


def test_the_classic_settings_list_carries_the_search_words(app, world, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the classic page renders form.csrf_token
    configure(default_ui='classic')
    response, soup = fetch(app, '/user/settings', world['member'])
    assert response.status_code == 200 and not is_ported(soup)
    languages = _list(soup)
    assert languages.has_attr('data-checklist-search')
    assert {name: languages[name] for name in WORDS} == WORDS
    assert languages['data-checklist-input-class'] == 'form-control'
    assert languages['data-checklist-button-class'] == 'btn btn-outline-secondary'
    assert len(languages.find_all('input', type='checkbox')) >= 3
    assert '/static/js/checklist_search.js' in _scripts(soup)


def test_what_is_sent_is_unchanged(app, world):
    """The checkboxes keep their name and values, so saving reads them as before."""
    english = Language.query.filter_by(code='en').first()
    response, soup = fetch(app, '/user/settings', world['member'])
    boxes = _list(soup).find_all('input', type='checkbox')
    assert {box['name'] for box in boxes} == {'read_languages'}
    assert str(english.id) in {box['value'] for box in boxes}
