"""Calm reading (spec 2026-12-17-calm-reading-design.md): prose styles and footnotes, read posts dimmed, "You're caught
up" on the Community home, subscription levels, the notification badge, share to join, reading position and new
comments, and the calm reading style with collapsible side cards."""
import importlib.util
import re
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

from app import db
from app.models import utcnow
from app.reading import caught_up_index
from app.utils import markdown_to_html
from tests.factories import make_post
from tests.test_modern_ui_closeout import signed_in, soup_of
from tests.test_modern_ui_pages import build_world, fetch, is_ported

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session):
    return build_world()


def css(app) -> str:
    return (Path(app.static_folder) / 'css' / 'modern' / 'components.css').read_text()


class TestProse:
    def test_every_modern_page_loads_the_prose_script_with_its_words(self, app, world):
        response, soup = fetch(app, f"/post/{world['post'].id}")
        assert response.status_code == 200 and is_ported(soup)
        script = soup.find('script', id='m-prose-js')
        assert script['type'] == 'module' and script['nonce']
        assert script['src'].split('?')[0] == '/static/js/prose.js'
        assert script['data-table-label'] == 'Table, scrolls sideways'
        assert script['data-footnote-label'] == 'Footnote'

    def test_text_has_flow_blockquotes_tables_and_code(self, app):
        """reset.css zeroes paragraph and blockquote margins; post, comment and note text set their own."""
        sheet = css(app)
        scope = ':is(.m-prose, .m-comment-body, .m-note-body)'
        for selector in (' :is(p, ul, ol, blockquote, pre, details, hr, .m-table-scroll, table, figure)', ' blockquote',
                         ' :is(th, td)', ' pre', ' code', ' :is(ul, ol)'):
            assert f'{scope}{selector} {{' in sheet, selector
        quote = re.search(r':is\(\.m-prose, \.m-comment-body, \.m-note-body\) blockquote \{([^}]*)\}', sheet).group(1)
        assert 'border-inline-start' in quote, 'a quote is set apart by a rule, not by colour alone'
        assert '.m-table-scroll { max-width: 100%; overflow-x: auto; }' in sheet
        assert '.m-table-scroll :is(th, td) { overflow-wrap: normal; }' in sheet
        assert '.m-footnote-pop {' in sheet

    def test_a_post_with_a_table_and_a_footnote_keeps_the_markup_the_script_needs(self, app, world):
        """The script finds footnotes by their #fragment links and <li> ids, which allowlist_html keeps (with a
        suffix of its own, the same on the link and the note)."""
        post = world['post']
        post.body = 'A claim.[^1]\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n[^1]: The source.'
        post.body_html = markdown_to_html(post.body)
        db.session.commit()
        _response, soup = fetch(app, f'/post/{post.id}')
        body = soup.find(class_='m-thread-body')
        assert body and 'm-prose' in body['class']
        assert body.find('table')
        ref = body.find('sup', class_='footnote-ref').find('a')
        note = body.find('li', id=ref['href'][1:])
        assert note and 'The source.' in note.get_text()


class TestReadPosts:
    def test_a_visited_title_is_dimmed_and_hover_still_shows_the_link(self, app):
        sheet = css(app)
        assert '.m-post-title a:visited, .m-tube-title a:visited { color: var(--m-color-text-muted); }' in sheet
        # the hover rule has the same specificity, so it must come later to win over :visited
        assert sheet.index('.m-post-title a:visited') < sheet.index('.m-post-title a:hover')

    def test_a_card_title_is_a_plain_link_the_browser_can_mark_visited(self, app, world):
        post = world['post']
        _response, soup = fetch(app, '/home/new/all', world['member'])
        link = soup.find('article', id=f'post_{post.id}').find('h3', class_='m-post-title').find('a')
        assert link['href'] in (post.slug, f'/post/{post.id}')


class TestCaughtUpIndex:
    NOW = datetime(2026, 12, 17, 12, 0)

    def test_nothing_seen_yet_marks_nothing(self):
        assert caught_up_index([self.NOW], None, lambda at: at) is None

    def test_the_first_item_from_no_later_than_the_visit(self):
        items = [self.NOW, self.NOW - timedelta(hours=1), self.NOW - timedelta(hours=2)]
        assert caught_up_index(items, self.NOW - timedelta(hours=1), lambda at: at) == 1
        assert caught_up_index(items, self.NOW, lambda at: at) == 0, 'all seen: the divider leads'
        assert caught_up_index(items, self.NOW - timedelta(days=1), lambda at: at) is None, 'all new: no divider'

    def test_an_item_without_a_time_counts_as_seen(self):
        assert caught_up_index([self.NOW, None], self.NOW - timedelta(hours=1), lambda at: at) == 1


def aged_post(world, title, hours_ago):
    post = make_post(world['community'], world['member'], f'https://test.piefed.local/post/{title}', title=title)
    post.posted_at = utcnow() - timedelta(hours=hours_ago)
    post.body_html = '<p>text</p>'
    db.session.commit()
    return post


def card_ids_and_divider(soup):
    """The feed's children in order: each card's id, and 'caught-up' where the divider is."""
    feed = soup.find('div', class_='m-feed')
    return [('caught-up' if 'm-caught-up' in (child.get('class') or []) else child.get('id'))
            for child in feed.find_all(['article', 'p'], recursive=False)]


class TestHomeCaughtUp:
    def test_the_second_visit_marks_where_new_ends_since_the_first(self, app, world):
        old = aged_post(world, 'OLD', 5)
        world['post'].posted_at = utcnow() - timedelta(hours=6)
        db.session.commit()
        member = world['member']
        client, _token = signed_in(app, member)
        first = soup_of(client.get('/home/new/subscribed'))
        assert not first.find(class_='m-caught-up'), 'the first visit has nothing to compare with'
        db.session.refresh(member)
        first_visit = member.home_seen_at
        assert first_visit is not None
        new = aged_post(world, 'NEW', 0)
        new.posted_at = utcnow()
        db.session.commit()
        soup = soup_of(client.get('/home/new/subscribed'))
        assert card_ids_and_divider(soup) == [f'post_{new.id}', 'caught-up', f'post_{old.id}', f"post_{world['post'].id}"]
        divider = soup.find('p', class_='m-caught-up')
        assert "You're caught up" in divider.get_text()
        assert divider.find('time')['datetime'] == first_visit.isoformat() + 'Z'
        db.session.refresh(member)
        assert member.home_seen_at > first_visit

    def test_nothing_new_puts_the_divider_first(self, app, world):
        client, _token = signed_in(app, world['member'])
        client.get('/home/new/subscribed')
        soup = soup_of(client.get('/home/new/subscribed'))
        assert card_ids_and_divider(soup)[0] == 'caught-up'

    @pytest.mark.parametrize('path', ['/home/hot/subscribed', '/home/new/all', '/home/new/local', '/home/new/subscribed?page=1',
                                      '/home/new/subscribed?fragment=1', '/home/top/subscribed'])
    def test_other_sorts_views_pages_and_refreshes_neither_mark_nor_record(self, app, world, path):
        member = world['member']
        member.home_seen_at = utcnow() - timedelta(days=1)
        db.session.commit()
        before = member.home_seen_at
        client, _token = signed_in(app, member)
        response = client.get(path)
        assert response.status_code == 200
        assert not soup_of(response).find(class_='m-caught-up')
        db.session.refresh(member)
        assert member.home_seen_at == before

    def test_a_visitor_has_none(self, app, world):
        _response, soup = fetch(app, '/home/new/popular')
        assert not soup.find(class_='m-caught-up')

    def test_live_neither_marks_nor_records(self, app, world):
        member = world['member']
        client, _token = signed_in(app, member)
        with patch('app.main.routes.home_live_available', return_value=True):
            response = client.get('/home/live/subscribed')
        assert response.status_code == 200 and not soup_of(response).find(class_='m-caught-up')
        db.session.refresh(member)
        assert member.home_seen_at is None


MIGRATION = Path(__file__).resolve().parent.parent / 'migrations' / 'versions' / 'c8e4a2f6d1b9_calm_reading.py'
COLUMNS = {('user', 'home_seen_at'), ('user', 'reading_style'), ('community_member', 'feed_level')}


def load_migration():
    spec = importlib.util.spec_from_file_location('calm_reading_migration', MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def present(connection):
    return {(table, c['name']) for table in ('user', 'community_member') for c in inspect(connection).get_columns(table)
            if (table, c['name']) in COLUMNS}


class TestMigration:
    def test_the_revision_chain(self):
        migration = load_migration()
        assert (migration.revision, migration.down_revision) == ('c8e4a2f6d1b9', 'f2b7d9a4c6e8')

    def test_the_columns_and_their_defaults(self, app, db_session):
        with db.engine.connect() as connection:
            columns = {(table, c['name']): c for table in ('user', 'community_member')
                       for c in inspect(connection).get_columns(table)}
        assert columns[('user', 'home_seen_at')]['nullable'] is True
        style = columns[('user', 'reading_style')]
        assert style['nullable'] is False and style['type'].length == 10 and 'standard' in style['default']
        level = columns[('community_member', 'feed_level')]
        assert level['nullable'] is False and level['default'].split('::')[0].strip("'") == '0'

    def test_downgrade_then_upgrade_removes_and_restores_the_columns(self, app, db_session):
        db.session.close()
        migration = load_migration()
        with db.engine.connect() as connection:
            transaction = connection.begin()
            try:
                connection.execute(text("SET LOCAL lock_timeout = '5s'"))
                with Operations.context(MigrationContext.configure(connection)):
                    migration.downgrade()
                    assert present(connection) == set()
                    migration.upgrade()
                assert present(connection) == COLUMNS
            finally:
                transaction.rollback()
