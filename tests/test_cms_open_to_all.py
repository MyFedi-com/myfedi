"""A CMS page open to every visitor (CmsPage.open_to_all): its column and migration, the memoised set of open URLs the
bot challenge's gate reads (app.cms.open_page_urls) and when it is forgotten, and the login gate on a site that
requires login.
"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from cachelib import SimpleCache
from flask import g
from sqlalchemy import text

from app import db
from app.cms import cms_nav_links_changed, open_page_urls
from app.extensions import cache
from app.models import CmsPage, Site


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    return SimpleNamespace(app=app, client=app.test_client())


def a_page(url='/data-deletion', **flags):
    page = CmsPage(url=url, title='Deleting your data', body='ask us', body_html='<p>ask us</p>', **flags)
    db.session.add(page)
    db.session.commit()
    return page


class TestTheColumn:
    def test_a_page_is_not_open_unless_it_says_so(self, env):
        assert a_page().open_to_all is False


class TestTheOpenUrls:
    """The set the gate reads: open pages that are not members-only."""
    def test_it_holds_the_open_pages_only(self, env):
        a_page()
        a_page('/open', open_to_all=True)
        a_page('/both', open_to_all=True, members_only=True)
        assert open_page_urls() == frozenset({'/open'})

    def test_it_is_memoised_and_forgotten_when_a_page_changes(self, env, monkeypatch):
        """With a real cache, as production has: a change is not seen until cms_nav_links_changed, which every save,
        delete and import calls."""
        monkeypatch.setitem(env.app.extensions['cache'], cache, SimpleCache())
        page = a_page(open_to_all=True)
        assert open_page_urls() == frozenset({'/data-deletion'})
        page.open_to_all = False
        db.session.commit()
        assert open_page_urls() == frozenset({'/data-deletion'})
        cms_nav_links_changed()
        assert open_page_urls() == frozenset()
        page.open_to_all = True
        db.session.commit()
        cms_nav_links_changed()
        assert open_page_urls() == frozenset({'/data-deletion'})


class TestTheLoginGate:
    """The login gate lets every unrouted request through to the 404 handler, so on a site that requires login an open
    page is read signed-out, and a members-only one still sends the visitor to log in."""
    @pytest.fixture
    def private(self, env):
        g.site.private_instance = True
        db.session.commit()
        return env

    def test_an_open_page_is_read_signed_out(self, private):
        a_page(open_to_all=True)
        response = private.client.get('/data-deletion')
        assert response.status_code == 200 and b'ask us' in response.data

    def test_members_only_still_sends_a_visitor_to_log_in(self, private):
        a_page(open_to_all=True, members_only=True)
        response = private.client.get('/data-deletion')
        assert response.status_code == 302 and '/auth/login' in response.headers['Location']


def load_migration():
    """The migration that added open_to_all, as a module."""
    path = next(Path(__file__).parent.parent.glob('migrations/versions/*_cms_page_open_to_all.py'))
    spec = spec_from_file_location('cms_open_to_all_migration', path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


class TestTheMigration:
    """The test schema comes from the models, so the column is dropped first; the rollback restores it."""

    @pytest.fixture
    def before_the_migration(self, env):
        connection = db.session.connection()
        connection.execute(text('ALTER TABLE cms_page DROP COLUMN open_to_all'))
        connection.execute(text("INSERT INTO cms_page (url, title, body, body_html) "
                                "VALUES ('/data-deletion', 'Deleting', 'ask us', '<p>ask us</p>')"))
        yield connection
        db.session.rollback()

    def migrate(self, connection, direction='upgrade'):
        with Operations.context(MigrationContext.configure(connection)):
            getattr(load_migration(), direction)()

    def columns(self, connection):
        return {row[0] for row in connection.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'cms_page'"))}

    def test_a_page_that_was_there_stays_behind_the_check(self, before_the_migration):
        self.migrate(before_the_migration)
        assert before_the_migration.execute(text(
            "SELECT open_to_all FROM cms_page WHERE url = '/data-deletion'")).scalar() is False

    def test_the_downgrade_takes_the_column_away(self, before_the_migration):
        self.migrate(before_the_migration)
        self.migrate(before_the_migration, 'downgrade')
        assert 'open_to_all' not in self.columns(before_the_migration)
