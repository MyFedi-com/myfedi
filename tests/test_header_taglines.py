"""The header taglines (domain_config.taglines): one per line, set on the Site page. The modern interface's header shows
one at random after the brand, as a fortune program picks one, and puts the search beside the mode pill at the far end.
Blank shows none. A sister domain's blank taglines are the default domain's.
"""
from pathlib import Path
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import inspect

from alembic.migration import MigrationContext
from alembic.operations import Operations

from app import cache, db
from app.admin.forms import TAGLINES_MAX_LENGTH, SiteProfileForm
from app.admin.routes import BRANDING_FIELDS
from app.branding import DERIVED_FIELDS, Branding, branding_for
from app.domain_config import clear as clear_cache
from app.models import DEFAULT_DOMAIN_VALUES, TENANT_COLUMNS
from app.request_hooks import BrandingOnUse
from tests.conftest import forget_login
from tests.test_admin_domain_branding import own_row, save
from tests.test_branding import load_migration
from tests.test_modern_ui import configure
from tests.test_project_links import post_profile, site_row

pytestmark = pytest.mark.usefixtures('site')

REPO = Path(__file__).parent.parent


def branding(**values) -> Branding:
    return Branding(**{**dict.fromkeys(Branding._fields, ''), **values})


@pytest.mark.parametrize('taglines, listed', [
    ('', []),
    ('\n \n\t\n', []),
    ('Take your feed back.', ['Take your feed back.']),
    ('  One  \n\nTwo\r\nThree\n', ['One', 'Two', 'Three']),
    ('<b>bold</b>\nA & B', ['<b>bold</b>', 'A & B']),
], ids=['blank', 'only-whitespace', 'one', 'trimmed-and-blank-lines-skipped', 'kept-as-written'])
def test_the_taglines_are_its_non_blank_lines_trimmed(taglines, listed):
    assert branding(taglines=taglines).tagline_list == listed


def test_no_taglines_is_no_tagline():
    with patch('app.branding.secrets.choice') as choice:
        assert branding(taglines=' \n ').tagline == ''
    choice.assert_not_called()


def test_a_tagline_is_one_of_them_picked_at_random():
    shown = branding(taglines='One\nTwo\nThree')
    with patch('app.branding.secrets.choice', side_effect=lambda items: items[-1]) as choice:
        assert shown.tagline == 'Three'
    choice.assert_called_once_with(['One', 'Two', 'Three'])
    assert {shown.tagline for _ in range(200)} == {'One', 'Two', 'Three'}   # 3 * (2/3)^200: never misses one


def test_templates_may_read_the_tagline():
    assert {'tagline', 'tagline_list'} <= set(DERIVED_FIELDS)
    on_use = BrandingOnUse()
    with patch('app.request_hooks.current_branding', return_value=branding(taglines='Only one')):
        assert (on_use.tagline, on_use.tagline_list) == ('Only one', ['Only one'])


def test_each_domain_has_taglines_and_the_first_starts_with_none():
    assert 'taglines' in TENANT_COLUMNS and DEFAULT_DOMAIN_VALUES['taglines'] == ''


def header(app):
    forget_login()
    soup = BeautifulSoup(app.test_client().get('/keyboard_shortcuts').get_data(as_text=True), 'html.parser')
    return soup.find('header', class_='m-header')


def modern(**values):
    configure(default_ui='modern', **values)
    cache.clear()
    clear_cache()


def test_the_header_shows_no_tagline_until_some_are_set(app):
    modern(taglines='')
    assert header(app).find(class_='m-tagline') is None
    modern(taglines=None)
    assert header(app).find(class_='m-tagline') is None
    modern(taglines='Take your feed back.')
    tagline = header(app).find('p', class_='m-tagline')
    assert tagline.get_text() == 'Take your feed back.' and tagline['title'] == 'Take your feed back.'


def test_the_header_reads_out_brand_tagline_search_modes_tools_in_that_order(app):
    modern(taglines='Scroll less. Talk more.')
    order = [child['class'][0] for child in header(app).find_all(recursive=False)]
    assert order == ['m-brand', 'm-tagline', 'm-search', 'm-modes', 'm-tools']


def test_the_header_shows_one_of_the_taglines(app):
    modern(taglines='One\nTwo\nThree')
    with patch('app.branding.secrets.choice', side_effect=lambda items: items[1]):
        assert header(app).find(class_='m-tagline').get_text() == 'Two'


def test_a_tagline_is_text_not_markup(app):
    modern(taglines='<script>alert(1)</script> & "quoted"')
    tagline = header(app).find(class_='m-tagline')
    assert tagline.find('script') is None
    assert tagline.get_text() == '<script>alert(1)</script> & "quoted"' == tagline['title']


def test_the_css_puts_the_search_at_the_far_end_and_shows_the_tagline_where_there_is_room():
    css = (REPO / 'app' / 'static' / 'css' / 'modern' / 'components.css').read_text()
    rules = {line.split('{')[0].strip(): line for line in css.splitlines() if line.startswith('.m-')}
    assert 'margin-inline-start: auto' in rules['.m-search']
    assert 'margin-inline-start' not in rules['.m-modes']   # beside the search, not pushed away from it
    assert 'flex: 1 1 0' in rules['.m-tagline'] and 'text-overflow: ellipsis' in rules['.m-tagline']
    lines = css.splitlines()
    assert '@media (min-width: 72rem) { .m-search { flex: 0 1 clamp(12rem, 100vw - 58rem, 20rem); } }' in lines
    assert '@media (max-width: 71.99rem) { .m-tagline { display: none; } }' in lines
    # a phone's search has a line of its own, from its start, and the pill and tools go to the end of theirs
    assert lines.index('@media (max-width: 52rem) { .m-search { margin-inline-start: 0; } }') > \
        lines.index(rules['.m-search'])
    phone = css.split('@media (max-width: 52rem) {', 1)[1].split('\n}', 1)[0]
    assert '.m-modes { margin-inline-start: auto; }' in phone


def test_the_site_page_offers_the_taglines_beside_the_tagline():
    text = (REPO / 'app' / 'templates' / 'admin' / 'site.html').read_text()
    assert 'tenant_field(form.description, ' in text
    assert text.index('tenant_field(form.taglines, ') > text.index('tenant_field(form.description, ')
    assert SiteProfileForm.__dict__['taglines'].field_class.__name__ == 'TextAreaField'
    assert 'taglines' in BRANDING_FIELDS   # a sister domain's branding editor may set them


def test_the_site_profile_saves_and_clears_the_taglines(admin_site_profile_admin_client):
    client, token = admin_site_profile_admin_client
    assert post_profile(client, token, taglines='One\nTwo').status_code == 302
    assert site_row().taglines == 'One\nTwo'
    post_profile(client, token, taglines='')
    assert site_row().taglines == ''


@pytest.mark.parametrize('value', ['bad\x00nul', 'a' * (TAGLINES_MAX_LENGTH + 1)], ids=['nul', 'too-long'])
def test_the_site_profile_refuses_bad_taglines(admin_site_profile_admin_client, value):
    client, token = admin_site_profile_admin_client
    post_profile(client, token, taglines='Kept')
    post_profile(client, token, taglines=value)
    assert site_row().taglines == 'Kept'


def test_the_longest_taglines_are_taken(admin_site_profile_admin_client):
    client, token = admin_site_profile_admin_client
    longest = 'a' * TAGLINES_MAX_LENGTH
    assert post_profile(client, token, taglines=longest).status_code == 302
    assert site_row().taglines == longest


def test_a_sister_domain_has_its_own_taglines_or_the_default_domains(admin_domain_branding_admin,
                                                                   admin_domain_branding_domains):
    shop, first = admin_domain_branding_domains['shop'], admin_domain_branding_domains['first']
    configure(taglines='First one')
    assert save(admin_domain_branding_admin, shop, taglines='Shop one\nShop two').status_code == 302
    assert own_row(shop).taglines == 'Shop one\nShop two'
    assert branding_for(shop).tagline_list == ['Shop one', 'Shop two']
    assert branding_for(first).tagline_list == ['First one']
    save(admin_domain_branding_admin, shop, taglines='')
    assert own_row(shop).taglines == ''
    assert branding_for(shop).tagline_list == ['First one']   # blank: the default domain's


def test_the_migration_adds_and_drops_the_column(db_session):
    migration = load_migration('f2c6a8e1b4d7_domain_config_taglines.py')
    db.session.commit()

    def columns():
        return {column['name'] for column in inspect(db.session.connection()).get_columns('domain_config')}
    try:
        with Operations.context(MigrationContext.configure(db.session.connection())):
            migration.downgrade()
            assert 'taglines' not in columns()
            migration.upgrade()
            assert 'taglines' in columns()
        db.session.commit()
    finally:
        db.session.rollback()
