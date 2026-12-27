"""The Join link (`domain_config.join_url`), where the Join button and the site menu's Join lead. Blank means PieFed's
own sign-up, by way of the server chooser (/auth/instance_chooser). An admin may name a page on this site or another
address.
"""
import pytest
from bs4 import BeautifulSoup
from sqlalchemy import inspect
from wtforms import Form, StringField
from wtforms.validators import ValidationError

from alembic.migration import MigrationContext
from alembic.operations import Operations

from app import cache, db
from app.admin.forms import SiteProfileForm, path_or_web_url_or_blank
from app.domain_config import clear as clear_cache
from tests.conftest import forget_login
from tests.test_branding import load_migration
from tests.test_modern_ui import configure
from tests.test_project_links import post_profile, site_row

pytestmark = pytest.mark.usefixtures('site')


class _Form(Form):
    link = StringField()


def check(value):
    form = _Form(data={'link': value})
    path_or_web_url_or_blank(form, form.link)
    return form.link.data


@pytest.mark.parametrize('value, kept', [
    ('', ''), (None, ''), ('   ', ''), ('/subscribe', '/subscribe'), ('  /subscribe  ', '/subscribe'),
    ('/c/news?sort=new#top', '/c/news?sort=new#top'), ('https://example.com/join', 'https://example.com/join'),
    ('http://example.com', 'http://example.com'),
])
def test_a_path_a_web_url_or_blank_is_accepted(value, kept):
    assert check(value) == kept


@pytest.mark.parametrize('value', [
    'javascript:alert(1)', 'subscribe', 'example.com/join', '//elsewhere.example/join', '/\\elsewhere.example',
    'data:text/html,hi', '/sub scribe', '/sub\tscribe', '/sub\x01scribe', 'mailto:someone@example.com',
])
def test_anything_else_is_refused(value):
    with pytest.raises(ValidationError):
        check(value)


def test_the_site_profile_saves_and_clears_the_join_link(admin_site_profile_admin_client):
    client, token = admin_site_profile_admin_client
    assert post_profile(client, token, join_url='  /subscribe ').status_code == 302
    assert site_row().join_url == '/subscribe'
    post_profile(client, token, join_url='')
    assert site_row().join_url == ''


@pytest.mark.parametrize('value', ['javascript:alert(1)', '//elsewhere.example/', '/' + 'a' * 300])
def test_the_site_profile_refuses_a_bad_join_link(admin_site_profile_admin_client, value):
    client, token = admin_site_profile_admin_client
    post_profile(client, token, join_url='/subscribe')
    post_profile(client, token, join_url=value)
    assert site_row().join_url == '/subscribe'


def test_the_site_page_offers_the_join_link_with_the_default_as_its_placeholder():
    from pathlib import Path
    text = (Path(__file__).parent.parent / 'app' / 'templates' / 'admin' / 'site.html').read_text()
    assert 'tenant_field(form.join_url, ' in text
    assert SiteProfileForm.__dict__['join_url'].kwargs['render_kw']['placeholder'] == '/auth/instance_chooser'


def join_links(app) -> list[str]:
    forget_login()
    soup = BeautifulSoup(app.test_client().get('/keyboard_shortcuts').get_data(as_text=True), 'html.parser')
    header = soup.find(class_='m-tools').find('a', class_='m-join')['href']
    menu = soup.find('ul', class_='m-site-menu-account').find('a', string='Join')['href']
    return [header, menu]


def test_join_goes_to_the_sign_up_until_a_link_is_set(app, site):
    configure(default_ui='modern')
    assert join_links(app) == ['/auth/instance_chooser', '/auth/instance_chooser']
    configure(join_url='/subscribe')
    cache.clear()
    clear_cache()
    assert join_links(app) == ['/subscribe', '/subscribe']
    configure(join_url='https://example.com/join')
    cache.clear()
    clear_cache()
    assert join_links(app) == ['https://example.com/join', 'https://example.com/join']


def test_the_migration_adds_and_drops_the_column(db_session):
    migration = load_migration('c7e2a9f4b1d3_domain_config_join_url.py')
    db.session.commit()

    def columns():
        return {column['name'] for column in inspect(db.session.connection()).get_columns('domain_config')}
    try:
        with Operations.context(MigrationContext.configure(db.session.connection())):
            migration.downgrade()
            assert 'join_url' not in columns()
            migration.upgrade()
            assert 'join_url' in columns()
        db.session.commit()
    finally:
        db.session.rollback()
