"""The calm reading features of the modern UI: prose styles and footnotes, read posts dimmed, "You're caught up" on the
Community home, the level of each joined community, the notification badge, sharing a link to join, the reading position
and new comments, and the calm reading style with its side cards.
"""
import importlib.util
import re
from collections import Counter
from urllib.parse import parse_qs, urlsplit
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask_login import current_user, login_user
from sqlalchemy import inspect, text

from app import db
from app.constants import NOTIF_COMMUNITY, NOTIF_MENTION, NOTIF_REPLY, NOTIF_USER, SUBSCRIPTION_PENDING
from app.feed_levels import FRONT_PAGE, QUIET, SAVED, feed_level, has_quiet, membership, memberships, parse_level, \
    set_level
from app.models import CommunityMember, Notification, utcnow
from app.community.live import home_live_available, live_available, live_wanted
from app.reading import READING_STYLES, SUBSCRIPTION_NOTIFS, calm_reading, caught_up_index, notification_badge
from app.share_target import shared_actor
from app.utils import markdown_to_html
from tests.conftest import forget_login
from tests.factories import make_community, make_community_member, make_feed, make_instance, make_post, \
    make_post_reply, make_user
from tests.test_modern_ui import configure
from tests.test_modern_ui_closeout import MODERN, signed_in, soup_of
from tests.test_user_settings import settings_payload
from tests.test_modern_ui_pages import build_world, fetch, is_ported

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session):
    return build_world()


def css(app) -> str:
    """The modern UI's component stylesheet, as text."""
    return (Path(app.static_folder) / 'css' / 'modern' / 'components.css').read_text()


class TestProse:
    """The styles of members' text, and the script that adds scrolling tables and footnote pop-ups to it."""
    def test_every_modern_page_loads_the_prose_script_with_its_words(self, app, world):
        response, soup = fetch(app, f"/post/{world['post'].id}")
        assert response.status_code == 200 and is_ported(soup)
        script = soup.find('script', id='m-prose-js')
        assert script['type'] == 'module' and script['nonce']
        assert script['src'].split('?')[0] == '/static/js/prose.js'
        assert script['data-table-label'] == 'Table, scrolls sideways'
        assert script['data-footnote-label'] == 'Footnote'

    def test_text_has_flow_blockquotes_tables_and_code(self, app):
        """reset.css zeroes paragraph and blockquote margins, so post, comment and note text must set their own."""
        sheet = css(app)
        scope = ':is(.m-prose, .m-comment-body, .m-note-body)'
        for selector in (' :is(p, ul, ol, blockquote, pre, details, hr, .m-table-scroll, table, figure)', ' blockquote',
                         ' :is(th, td)', ' pre', ' code', ' :is(ul, ol)'):
            assert f'{scope}{selector} {{' in sheet, selector
        quote = re.search(r':is\(\.m-prose, \.m-comment-body, \.m-note-body\) blockquote \{([^}]*)\}', sheet).group(1)
        assert 'border-inline-start' in quote, 'a quote is set apart by a rule, not by colour alone'
        assert re.search(r'\.m-table-scroll \{[^}]*max-width: 100%; overflow-x: auto; \}', sheet)
        assert '.m-table-scroll :is(th, td) { overflow-wrap: normal; }' in sheet
        assert '.m-footnote-pop {' in sheet

    def test_a_post_with_a_table_and_a_footnote_keeps_the_markup_the_script_needs(self, app, world):
        """The script finds footnotes by their #fragment links and <li> ids, which allowlist_html keeps with a suffix of
        its own, the same on the link and the note.
        """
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
        # The hover rule has the same specificity, so it must come later to win over :visited.
        assert sheet.index('.m-post-title a:visited') < sheet.index('.m-post-title a:hover')

    def test_a_card_title_is_a_plain_link_the_browser_can_mark_visited(self, app, world):
        post = world['post']
        _response, soup = fetch(app, '/home/new/all', world['member'])
        link = soup.find('article', id=f'post_{post.id}').find('h3', class_='m-post-title').find('a')
        assert link['href'] in (post.slug, f'/post/{post.id}')


class TestCaughtUpIndex:
    """caught_up_index: where a feed's divider goes, given each item's time and the last visit."""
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
    """A post in the member's community, `hours_ago` old."""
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
    """The divider on the Community home, which appears only on the first page of Joined sorted by New."""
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
    """The migration as a module, as alembic loads it from its file."""
    spec = importlib.util.spec_from_file_location('calm_reading_migration', MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def present(connection):
    """Which of the migration's columns the database has."""
    return {(table, c['name']) for table in ('user', 'community_member') for c in inspect(connection).get_columns(table)
            if (table, c['name']) in COLUMNS}


class TestMigration:
    """The migration behind these features. It is run down and up in a transaction that is rolled back."""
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


@pytest.fixture
def levels(world):
    """Three more communities the member joined, one at each level, each with a post, and one they were banned from."""
    member = world['member']
    made = {}
    for name, level in (('quietone', QUIET), ('savedone', SAVED), ('frontone', FRONT_PAGE), ('bannedone', FRONT_PAGE)):
        community = make_community(name)
        db.session.commit()
        row = make_community_member(member, community)
        row.feed_level = level
        post = make_post(community, member, f'https://test.piefed.local/post/{name}', title=name.upper())
        post.body_html = '<p>text</p>'
        db.session.commit()
        made[name] = (community, post)
    db.session.query(CommunityMember).filter_by(user_id=member.id, community_id=made['bannedone'][0].id).update(
        {'is_banned': True})
    db.session.commit()
    world.update(made)
    return world


def titles(soup):
    """The titles of the posts on a page."""
    return {h3.get_text(strip=True) for h3 in soup.find_all('h3', class_='m-post-title')}


class TestLevelHelpers:
    """app.feed_levels' helpers for the level a member gives each joined community: Front page, Quiet or Saved."""
    @pytest.mark.parametrize('value, level', [('0', 0), ('1', 1), ('2', 2), (2, 2), ('3', None), ('-1', None),
                                              ('x', None), (None, None), ('', None), ('1.5', None)])
    def test_parse_level(self, value, level):
        assert parse_level(value) == level

    def test_membership_ignores_ids_out_of_range_and_banned_rows(self, app, levels):
        member = levels['member']
        assert membership(member.id, 0) is None and membership(member.id, 2 ** 31) is None
        assert membership(member.id, levels['bannedone'][0].id) is None
        assert membership(member.id, levels['quietone'][0].id).feed_level == QUIET

    def test_feed_level_is_the_viewers_own(self, app, levels):
        forget_login()
        with app.test_request_context():
            assert feed_level(levels['quietone'][0].id) is None, 'signed out'
        with app.test_request_context():
            login_user(levels['member'])
            assert feed_level(levels['quietone'][0].id) == QUIET
            assert feed_level(levels['community'].id) == FRONT_PAGE
            assert feed_level(None) is None
            assert feed_level(levels['bannedone'][0].id) is None
            assert feed_level(make_community('notjoined').id) is None

    def test_set_level_changes_only_a_members_row(self, app, levels):
        member = levels['member']
        assert set_level(member.id, levels['savedone'][0].id, FRONT_PAGE).feed_level == FRONT_PAGE
        assert set_level(member.id, levels['bannedone'][0].id, QUIET) is None
        assert set_level(member.id, 2 ** 40, QUIET) is None

    def test_has_quiet_and_memberships(self, app, levels):
        member = levels['member']
        assert has_quiet(member.id)
        set_level(member.id, levels['quietone'][0].id, FRONT_PAGE)
        assert not has_quiet(member.id)
        listed = [(community.name, level) for community, level in memberships(member.id)]
        assert ('bannedone', FRONT_PAGE) not in listed
        assert [name for name, _level in listed] == sorted(name for name, _level in listed)
        assert ('savedone', SAVED) in listed and ('woodworking', FRONT_PAGE) in listed

    def test_a_new_membership_starts_on_the_front_page(self, app, world):
        row = db.session.query(CommunityMember).filter_by(user_id=world['member'].id).one()
        assert row.feed_level == FRONT_PAGE


class TestHomeLevels:
    """What each level means on the Community home: Joined shows Front page communities, and a Quiet view shows Quiet
    ones.
    """
    def test_joined_shows_only_front_page_communities(self, app, levels):
        _response, soup = fetch(app, '/home/new/subscribed', levels['member'])
        shown = titles(soup)
        assert {'THE BENCH', 'FRONTONE'} <= shown
        assert not shown & {'QUIETONE', 'SAVEDONE', 'BANNEDONE'}

    def test_quiet_shows_only_quiet_communities_and_is_offered(self, app, levels):
        response, soup = fetch(app, '/home/new/quiet', levels['member'])
        assert response.status_code == 200
        assert titles(soup) == {'QUIETONE'}
        nav = soup.find('nav', attrs={'aria-label': 'Show posts from'})
        quiet = nav.find('a', href='/home/new/quiet')
        assert quiet and quiet.get('aria-current') == 'page'
        assert 'Posts from communities you set to Quiet' in soup.find('p', class_='m-feed-caption').get_text()

    def test_the_quiet_view_is_offered_only_with_a_quiet_community(self, app, levels):
        member = levels['member']
        _response, soup = fetch(app, '/home/new/subscribed', member)
        assert soup.find('nav', attrs={'aria-label': 'Show posts from'}).find('a', href='/home/new/quiet')
        set_level(member.id, levels['quietone'][0].id, SAVED)
        _response, soup = fetch(app, '/home/new/subscribed', member)
        assert not soup.find('nav', attrs={'aria-label': 'Show posts from'}).find('a', href='/home/new/quiet')
        _response, soup = fetch(app, '/home/new/quiet', member)
        assert soup.find('nav', attrs={'aria-label': 'Show posts from'}).find('a', href='/home/new/quiet'), \
            'kept while it is the view in use'
        assert titles(soup) == set()

    def test_the_classic_home_offers_it_too(self, app, levels):
        configure(default_ui='classic')
        _response, soup = fetch(app, '/home/new/subscribed', levels['member'])
        link = soup.find('a', href='/home/new/quiet')
        assert link and link.find('span', class_='fe-moon')
        _response, soup = fetch(app, '/home/new/quiet', levels['member'])
        assert 'QUIETONE' in soup.get_text() and 'SAVEDONE' not in soup.get_text()

    def test_a_visitor_asking_for_quiet_gets_a_page(self, app, levels):
        response, _soup = fetch(app, '/home/new/quiet')
        assert response.status_code == 200

    def test_the_live_fragment_follows_the_levels(self, app, levels):
        client, _token = signed_in(app, levels['member'])
        response = client.get('/home/live_posts/subscribed?after=0')
        shown = response.get_data(as_text=True)
        assert 'FRONTONE' in shown and 'QUIETONE' not in shown and 'SAVEDONE' not in shown


class TestYourCommunitiesPage:
    """The settings page that lists a member's communities and their levels."""
    def test_it_lists_every_community_with_its_level_pressed(self, app, levels):
        response, soup = fetch(app, '/user/settings/communities', levels['member'])
        assert response.status_code == 200
        quiet_row = soup.find('li', id=f"community-{levels['quietone'][0].id}")
        pressed = [b.get_text(strip=True) for b in quiet_row.find_all('button', attrs={'aria-pressed': 'true'})]
        assert pressed == ['Quiet']
        assert [b['value'] for b in quiet_row.find_all('button')] == ['0', '1', '2']
        assert quiet_row.find('form')['aria-labelledby'] == f"community-{levels['quietone'][0].id}-name"
        assert not soup.find('li', id=f"community-{levels['bannedone'][0].id}")
        legend = soup.find('section', id='levels').dl.get_text()
        assert 'Front page' in legend and 'Quiet' in legend and 'Saved' in legend

    def test_both_settings_navs_link_to_it(self, app, world):
        _response, soup = fetch(app, '/user/settings', world['member'])
        assert soup.find('a', href='/user/settings/communities').get_text(strip=True) == 'Your communities'
        configure(default_ui='classic')
        _response, soup = fetch(app, '/user/settings/communities', world['member'])
        assert soup.find('option', value='/user/settings/communities').has_attr('selected')

    def test_no_communities_says_so(self, app, world):
        db.session.query(CommunityMember).filter_by(user_id=world['member'].id).delete()
        db.session.commit()
        _response, soup = fetch(app, '/user/settings/communities', world['member'])
        assert 'You have not joined any communities yet.' in soup.get_text()

    def test_a_choice_is_saved_said_and_sent_back_to_its_row(self, app, levels):
        client, token = signed_in(app, levels['member'])
        community = levels['savedone'][0]
        response = client.post('/user/settings/communities', data={'csrf_token': token, 'community_id': community.id,
                                                                   'level': '1'})
        assert response.status_code == 302
        assert response.headers['Location'].endswith(f'/user/settings/communities#community-{community.id}')
        assert membership(levels['member'].id, community.id).feed_level == QUIET
        page = soup_of(client.get('/user/settings/communities'))
        assert 'savedone: Quiet. Its posts are in your Quiet view, not in Joined.' in page.get_text()

    @pytest.mark.parametrize('data, status', [({'level': '1'}, 400), ({'community_id': 'x', 'level': '1'}, 400),
                                              ({'community_id': '{id}', 'level': '7'}, 400),
                                              ({'community_id': '{id}'}, 400),
                                              ({'community_id': '{banned}', 'level': '1'}, 404),
                                              ({'community_id': str(10 ** 12), 'level': '1'}, 404)])
    def test_bad_posts_are_refused(self, app, levels, data, status):
        client, token = signed_in(app, levels['member'])
        filled = {key: value.format(id=levels['community'].id, banned=levels['bannedone'][0].id)
                  for key, value in data.items()}
        response = client.post('/user/settings/communities', data={'csrf_token': token, **filled})
        assert response.status_code == status

    def test_a_visitor_is_sent_to_log_in(self, app, world):
        response, _soup = fetch(app, '/user/settings/communities')
        assert response.status_code == 302 and '/auth/login' in response.headers['Location']


class TestShowLess:
    """"Show less" in a post's menu, which moves its community from Front page to Quiet."""
    def menu_items(self, app, member, post):
        client, _token = signed_in(app, member)
        soup = soup_of(client.get(f'/post/{post.id}/options_menu', headers=MODERN))
        return soup

    def test_a_front_page_member_is_offered_show_less(self, app, levels):
        community, post = levels['frontone']
        soup = self.menu_items(app, levels['member'], post)
        form = soup.find('form', action=f'/community/{community.id}/feed_level?level=1')
        assert form and form['hx-post'] == form['action'] and form.find('input', attrs={'name': 'back'})
        assert form.get_text(strip=True) == 'Show less from frontone'

    @pytest.mark.parametrize('which', ['quietone', 'savedone', 'bannedone'])
    def test_not_at_another_level_or_banned(self, app, levels, which):
        community, post = levels[which]
        soup = self.menu_items(app, levels['member'], post)
        assert not soup.find('form', action=re.compile(r'/feed_level'))

    def test_not_to_a_non_member_nor_on_a_microblogs_community(self, app, levels):
        other = make_user(levels['member'].instance, 'other', local=True)
        other.verified = True
        db.session.commit()
        assert not self.menu_items(app, other, levels['post']).find('form', action=re.compile(r'/feed_level'))
        levels['community'].kind = 'microblogs'
        db.session.commit()
        assert not self.menu_items(app, levels['member'], levels['post']).find('form', action=re.compile(r'/feed_level'))

    def test_htmx_moves_it_to_quiet_and_offers_undo(self, app, levels):
        community, _post = levels['frontone']
        client, token = signed_in(app, levels['member'])
        headers = dict(MODERN, **{'X-CSRFToken': token})
        response = client.post(f'/community/{community.id}/feed_level?level=1', data={'back': '1'}, headers=headers)
        assert response.status_code == 200
        soup = soup_of(response)
        assert soup.find('p', attrs={'role': 'status'}).get_text() == \
            'frontone: Quiet. Its posts are in your Quiet view, not in Joined.'
        undo = soup.find('form')
        assert undo['action'] == f'/community/{community.id}/feed_level?level=0' and undo['hx-target'] == 'this'
        assert undo.find('button').get_text() == 'Undo'
        assert membership(levels['member'].id, community.id).feed_level == QUIET
        again = soup_of(client.post(undo['action'], data={'back': '1'}, headers=headers))
        assert again.find('p', attrs={'role': 'status'}).get_text().startswith('frontone: Front page.')
        assert again.find('form')['action'] == f'/community/{community.id}/feed_level?level=1'
        assert again.find('button').get_text() == 'Show less from frontone'
        assert membership(levels['member'].id, community.id).feed_level == FRONT_PAGE
        assert 'frontone:' not in client.get('/user/settings').get_data(as_text=True), 'htmx leaves no message behind'

    def test_without_scripts_it_goes_back_with_a_message(self, app, levels):
        community, _post = levels['frontone']
        client, token = signed_in(app, levels['member'])
        response = client.post(f'/community/{community.id}/feed_level?level=1', data={'csrf_token': token, 'back': '1'},
                               headers={'Referer': 'http://test.piefed.local/home/new/subscribed'})
        assert response.status_code == 302 and response.headers['Location'].endswith('/home/new/subscribed')
        page = client.get('/home/new/subscribed').get_data(as_text=True)
        assert 'frontone: Quiet. Its posts are in your Quiet view, not in Joined.' in page
        assert membership(levels['member'].id, community.id).feed_level == QUIET

    @pytest.mark.parametrize('query, status', [('?level=9', 400), ('', 400), ('?level=1', 404)])
    def test_bad_requests_are_refused(self, app, levels, query, status):
        client, token = signed_in(app, levels['member'])
        community = levels['bannedone'][0] if status == 404 else levels['frontone'][0]
        response = client.post(f'/community/{community.id}/feed_level{query}', data={'back': '1'},
                               headers=dict(MODERN, **{'X-CSRFToken': token}))
        assert response.status_code == status


def notify(user, notif_type, count, read=False):
    for n in range(count):
        db.session.add(Notification(title=f'n{n}', url='/', user_id=user.id, author_id=user.id, notif_type=notif_type,
                                    read=read))
    db.session.commit()


def badge_of(soup):
    return soup.find('a', class_='m-nav-alerts').find('span', class_='m-badge')


class TestNotificationBadge:
    """The badge counts what is aimed at the member. Unread posts from their subscriptions show only as a dot."""
    def unread(self, member, direct, subscriptions, read_subscriptions=0):
        """Give the member unread notifications of both kinds, and optionally read ones from a subscription."""
        notify(member, NOTIF_REPLY, direct)
        notify(member, NOTIF_COMMUNITY, subscriptions)
        notify(member, NOTIF_USER, read_subscriptions, read=True)
        member.unread_notifications = direct + subscriptions
        db.session.commit()

    def test_nothing_unread_shows_nothing(self, app, world):
        _response, soup = fetch(app, '/', world['member'])
        assert badge_of(soup) is None

    def test_the_number_counts_only_what_is_aimed_at_the_member(self, app, world):
        self.unread(world['member'], direct=2, subscriptions=3, read_subscriptions=4)
        _response, soup = fetch(app, '/', world['member'])
        badge = badge_of(soup)
        assert 'm-badge-dot' not in badge['class']
        # The number is seen. Screen readers hear it in words instead.
        assert badge.find('span', attrs={'aria-hidden': 'true'}).get_text() == '2'
        assert badge.find('span', class_='m-visually-hidden').get_text() == ', 2 unread'

    def test_subscriptions_alone_are_a_dot_with_words(self, app, world):
        self.unread(world['member'], direct=0, subscriptions=3)
        _response, soup = fetch(app, '/', world['member'])
        badge = badge_of(soup)
        assert badge['class'] == ['m-badge', 'm-badge-dot']
        assert badge.find('span', class_='m-visually-hidden').get_text() == ', new posts from your subscriptions'

    @pytest.mark.parametrize('notif_type', SUBSCRIPTION_NOTIFS)
    def test_each_bell_is_a_subscription(self, app, world, notif_type):
        notify(world['member'], notif_type, 1)
        world['member'].unread_notifications = 1
        db.session.commit()
        _response, soup = fetch(app, '/', world['member'])
        assert 'm-badge-dot' in badge_of(soup)['class']

    def test_the_dot_is_styled(self, app):
        assert '.m-badge-dot { width: 0.625rem; height: 0.625rem; padding: 0;' in css(app)

    def test_a_stale_column_never_counts_below_zero(self, app, world):
        member = world['member']
        notify(member, NOTIF_COMMUNITY, 5)
        member.unread_notifications = 2
        db.session.commit()
        with app.test_request_context():
            assert notification_badge(member) == (0, True)

    def test_notifications_hidden_here_are_left_out(self, app, world):
        member = world['member']
        notify(member, NOTIF_COMMUNITY, 2)
        notify(member, NOTIF_MENTION, 1)
        member.unread_notifications = 3
        db.session.commit()
        hidden = Counter({(NOTIF_COMMUNITY, None): 2, (NOTIF_MENTION, None): 1})
        with app.test_request_context(), patch('app.reading.unread_shown', return_value=0):
            assert notification_badge(member) == (0, False), 'nothing shown here at all'
        with app.test_request_context(), patch('app.reading.unread_shown', return_value=1), \
                patch('app.reading.hides_anything_here', return_value=True), \
                patch('app.reading.hidden_unread', return_value=hidden):
            assert notification_badge(member) == (1, False), "the mention shows; both subscriptions are hidden"
        with app.test_request_context(), patch('app.reading.unread_shown', return_value=1), \
                patch('app.reading.hides_anything_here', return_value=True), \
                patch('app.reading.hidden_unread', return_value=Counter({(NOTIF_COMMUNITY, None): 9})):
            assert notification_badge(member) == (1, False), 'never fewer than none'

    def test_it_is_worked_out_once_per_request(self, app, world):
        member = world['member']
        notify(member, NOTIF_COMMUNITY, 1)
        member.unread_notifications = 1
        db.session.commit()
        with app.test_request_context(), patch('app.reading.unread_shown', return_value=1):
            assert notification_badge(member) == (0, True)
            with patch('app.reading.db.session.query', side_effect=AssertionError('queried again')):
                assert notification_badge(member) == (0, True)


def share_page(app, url, user=None):
    """The part of the share page about the actor the shared `url` names, or None."""
    response, soup = fetch(app, '/share', user, query_string={'url': url, 'title': 'A link'})
    assert response.status_code == 200
    return soup.find('section', class_='shared_actor')


class TestShareToJoin:
    """Sharing a community's, person's or feed's address to the app offers to join or open it."""
    COMMUNITY_URL = 'https://test.piefed.local/c/woodworking'

    def test_a_known_community_offers_join_to_a_non_member(self, app, world):
        other = make_user(world['member'].instance, 'sharer', local=True)
        other.verified = True
        db.session.commit()
        section = share_page(app, self.COMMUNITY_URL, other)
        assert 'This link is the community' in section.find('h2').get_text()
        form = section.find('form')
        assert form['action'] == f"/community/{world['community'].link()}/subscribe" and form['method'] == 'post'
        assert form.find('input', attrs={'name': 'csrf_token'})
        assert section.find('a', href=f"/c/{world['community'].link()}").get_text() == 'Open the community'
        assert 'Or post the link to a community below.' in section.get_text()

    def test_a_member_is_told_so(self, app, world):
        section = share_page(app, self.COMMUNITY_URL, world['member'])
        assert 'You are a member.' in section.get_text() and not section.find('form')

    def test_a_pending_request_is_said(self, app, world):
        other = make_user(world['member'].instance, 'asker', local=True)
        db.session.commit()
        with patch('app.utils.User.subscribed', return_value=SUBSCRIPTION_PENDING):
            section = share_page(app, self.COMMUNITY_URL, other)
        assert 'Your request to join is waiting for an answer.' in section.get_text()

    def test_a_visitor_is_asked_to_log_in(self, app, world):
        section = share_page(app, self.COMMUNITY_URL)
        assert section.find('a', string='Log in to join')['href'].startswith('/auth/login?next=')

    def test_a_person_and_a_public_feed(self, app, world):
        member = world['member']
        member.ap_profile_id = f'https://test.piefed.local/u/{member.user_name}'  # as every real local account has
        db.session.commit()
        section = share_page(app, member.ap_profile_id, member)
        assert "profile" in section.find('h2').get_text()
        assert section.find('a', string='Open the profile')['href'] == f'/u/{member.link()}'
        remote = make_instance('feeds.example', software='piefed')
        feed = make_feed(remote, 'readinglist', public=True)
        section = share_page(app, feed.ap_profile_id, member)
        assert section.find('a', string='Open the feed')['href'] == f'/f/{feed.link()}'

    def test_an_unknown_remote_community_links_to_add_it(self, app, world):
        url = 'https://lemmy.example/c/bikes'
        section = share_page(app, url, world['member'])
        link = section.find('a', string='Find it and join')
        assert link['href'].startswith('/community/add_remote?')
        assert parse_qs(urlsplit(link['href']).query) == {'address': [url]}
        client, _token = signed_in(app, world['member'])
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            assert client.get(link['href']).status_code == 200
        assert render.call_args.kwargs['form'].address.data == url

    @pytest.mark.parametrize('url', ['https://example.com/some/article', 'https://test.piefed.local/c/nosuchthing',
                                     'not a url at all', 'https://lemmy.example/c/bikes/p/3',
                                     'https://lemmy.example/u/someone',
                                     'https://lemmy.example/x/c/bikes'])
    def test_anything_else_is_just_a_link_to_post(self, app, world, url):
        assert share_page(app, url, world['member']) is None

    def test_what_the_reader_may_not_see_is_not_named(self, app, world):
        world['community'].banned = True
        db.session.commit()
        assert share_page(app, self.COMMUNITY_URL, world['member']) is None
        member = world['member']
        member.ap_profile_id = f'https://test.piefed.local/u/{member.user_name}'
        db.session.commit()
        assert shared_actor_of(app, member.ap_profile_id)[0] == 'person'
        member.deleted = True
        db.session.commit()
        assert shared_actor_of(app, f'https://test.piefed.local/u/{member.user_name}') is None
        remote = make_instance('feeds.example', software='piefed')
        assert shared_actor_of(app, make_feed(remote, 'private').ap_profile_id) is None

    def test_a_blocklist_or_nothing_names_nothing(self, app, world):
        with app.test_request_context(), patch('app.share_target.find_actor_or_create', return_value=object()):
            assert shared_actor('https://lists.example/b/spam') is None
        with app.test_request_context():
            assert shared_actor(None) is None and shared_actor('') is None

    def test_add_remote_ignores_the_prefill_once_submitted(self, app, world):
        client, token = signed_in(app, world['member'])
        with patch('app.community.routes.search_for_community', return_value=None), \
                patch('app.community.routes.render_template', return_value='rendered') as render:
            response = client.post('/community/add_remote?address=https://ignored.example/c/x',
                                   data={'csrf_token': token, 'address': '!bikes@lemmy.example', 'submit': 'Search'})
        assert response.status_code == 200
        assert render.call_args.kwargs['form'].address.data == '!bikes@lemmy.example'

    def test_add_remote_without_a_prefill_starts_empty(self, app, world):
        client, _token = signed_in(app, world['member'])
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            client.get('/community/add_remote')
        assert not render.call_args.kwargs['form'].address.data


def shared_actor_of(app, url):
    """What `url` names for a signed-out reader."""
    forget_login()
    with app.test_request_context():
        return shared_actor(url)


class TestAppOnlyHint:
    def test_the_empty_feed_mentions_the_share_sheet_only_in_the_installed_app(self, app, world):
        db.session.query(CommunityMember).filter_by(user_id=world['member'].id).delete()
        db.session.commit()
        _response, soup = fetch(app, '/home/new/subscribed', world['member'])
        hint = soup.find('p', class_='m-app-only')
        assert 'Share its link to this app to join it.' in hint.get_text()
        sheet = css(app)
        assert '.m-app-only { display: none; }' in sheet
        assert '@media (display-mode: standalone) { .m-app-only { display: block; } }' in sheet


class TestReadingPosition:
    """What the post page gives reading.js, which finds new comments and resumes the reading position."""
    def test_the_post_page_loads_the_reading_script_with_the_servers_clock(self, app, world):
        before = datetime.now(timezone.utc).replace(microsecond=0)
        _response, soup = fetch(app, f"/post/{world['post'].id}")
        script = soup.find('script', id='m-reading-js')
        assert script['type'] == 'module' and script.get('nonce')
        assert '/static/js/reading.js' in script['src']
        assert script['data-post'] == str(world['post'].id)
        now = datetime.strptime(script['data-now'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        assert before <= now <= datetime.now(timezone.utc)
        assert script['data-many'] == '{n} new comments since your last visit'
        assert script['data-one'] == '1 new comment since your last visit'
        assert (script['data-new'], script['data-jump'], script['data-resume']) == \
            ('New', 'Go to the first', 'Continue where you left off')

    def test_only_a_post_page_loads_it(self, app, world):
        _response, soup = fetch(app, '/', world['member'])
        assert soup.find('script', id='m-reading-js') is None

    def test_each_comment_says_when_it_was_first_posted_in_utc(self, app, world):
        reply = make_post_reply(world['post'], world['member'])
        reply.posted_at = datetime(2026, 12, 1, 9, 30, 15, 123456)
        reply.edited_at = datetime(2026, 12, 5, 10, 0, 0)
        db.session.commit()
        _response, soup = fetch(app, f"/post/{world['post'].id}")
        item = soup.find('li', id=f'comment_{reply.id}')
        assert item['data-posted'] == '2026-12-01T09:30:15Z', 'when it was posted, not edited'

    def test_new_comments_and_the_resume_button_are_styled(self, app):
        sheet = css(app)
        assert '.m-comment-item.m-comment-new > .m-comment { border-inline-start: 3px solid var(--m-color-accent);' in sheet
        assert '.m-resume { position: fixed;' in sheet and '.m-new-comments {' in sheet


def calm(user):
    """Set the user's reading style to calm."""
    user.reading_style = 'calm'
    db.session.commit()


def side_cards(soup):
    """{card id: open?} for the home page's side cards."""
    return {details['data-card']: details.has_attr('open')
            for details in soup.find('aside', class_='m-side').find_all('details', class_='m-side-fold')}


class TestReadingStyle:
    """The reading style setting, and that calm readers get no live feeds."""
    def test_the_choices(self, app):
        assert READING_STYLES == ('standard', 'calm')

    def test_the_modern_settings_page_offers_it_and_saves_it(self, app, world):
        member = world['member']
        client, token = signed_in(app, member)
        soup = soup_of(client.get('/user/settings'))
        select = soup.find('select', attrs={'name': 'reading_style'})
        assert select.find_parent('section')['id'] == 'appearance'
        assert [o['value'] for o in select.find_all('option')] == ['standard', 'calm']
        assert select.find('option', selected=True)['value'] == 'standard'
        response = client.post('/user/settings', data=settings_payload(token, reading_style='calm'))
        assert response.status_code == 302
        db.session.refresh(member)
        assert member.reading_style == 'calm'
        soup = soup_of(client.get('/user/settings'))
        assert soup.find('select', attrs={'name': 'reading_style'}).find('option', selected=True)['value'] == 'calm'

    @pytest.mark.parametrize('sent', [{}, {'reading_style': 'loud'}])
    def test_a_page_without_it_or_a_bad_value_changes_nothing(self, app, world, sent):
        member = world['member']
        calm(member)
        client, token = signed_in(app, member)
        client.post('/user/settings', data=settings_payload(token, **sent))
        db.session.refresh(member)
        assert member.reading_style == 'calm'

    def test_the_settings_page_saves_how_profiles_are_shown(self, app, world):
        """The modern page's other select. A value it does not offer changes nothing."""
        member = world['member']
        client, token = signed_in(app, member)
        for sent, kept in (('grid', 'grid'), ('tiles', 'grid'), ('', '')):
            client.post('/user/settings', data=settings_payload(token, profiles_layout=sent))
            db.session.refresh(member)
            assert member.profiles_layout == kept, sent

    def test_the_classic_settings_page_does_not_offer_it(self, app):
        # The page is checked as source, as it cannot render here with CSRF off in tests.
        source = (Path(app.root_path) / 'templates' / 'user' / 'edit_settings.html').read_text()
        assert 'reading_style' not in source and 'form.profiles_layout' not in source

    def test_calm_reading_is_the_signed_in_viewers_choice(self, app, world):
        with app.test_request_context():
            assert calm_reading() is False, 'signed out'
            login_user(world['member'])
            assert calm_reading() is False
            calm(world['member'])
            assert calm_reading() is True

    def test_live_is_wanted_by_a_signed_in_standard_reader_only(self, app, world):
        member = world['member']
        assert live_wanted(member)
        calm(member)
        assert not live_wanted(member)
        assert not home_live_available(member, 'subscribed', 0, '')
        community = world['community']
        with patch('app.community.live.is_live_community', return_value=True):
            assert not live_available(community, member, 'posts', 1)
            member.reading_style = 'standard'
            assert live_available(community, member, 'posts', 1)
        with app.test_request_context():
            forget_login()
            assert not live_wanted(current_user)


class TestCalmHome:
    """The Community home for a calm reader: no Live sort, and side cards that start closed."""
    def test_a_standard_reader_gets_the_live_sort(self, app, world):
        _response, soup = fetch(app, '/home/new/subscribed', world['member'])
        assert soup.find('a', href='/home/live/subscribed')

    def test_a_calm_reader_gets_no_live_sort_and_live_is_new(self, app, world):
        calm(world['member'])
        _response, soup = fetch(app, '/home/new/subscribed', world['member'])
        assert not soup.find('a', href='/home/live/subscribed')
        response, soup = fetch(app, '/home/live/subscribed', world['member'])
        assert response.status_code == 200
        assert not soup.find(id='live_feed') and not soup.find(id='live_status')
        assert 'THE BENCH' in titles(soup)
        configure(default_ui='classic')
        _response, soup = fetch(app, '/home/new/subscribed', world['member'])
        assert not soup.find('a', href='/home/live/subscribed')

    def test_every_side_card_opens_and_closes_and_starts_open(self, app, world):
        _response, soup = fetch(app, '/home/new/subscribed', world['member'])
        cards = side_cards(soup)
        assert {'about_card', 'active_communities_card'} <= set(cards) and all(cards.values())
        about = soup.find('section', id='about_card')
        summary = about.find('details').find('summary', class_='m-side-summary')
        assert summary.find('h2', class_='m-side-title')['id'] == about['aria-labelledby'] == 'about_card-title'

    def test_a_calm_reader_starts_with_them_closed_but_about(self, app, world):
        calm(world['member'])
        _response, soup = fetch(app, '/home/new/subscribed', world['member'])
        cards = side_cards(soup)
        assert cards.pop('about_card') is True
        assert cards and not any(cards.values())

    def test_a_visitor_gets_them_open(self, app, world):
        _response, soup = fetch(app, '/')
        assert all(side_cards(soup).values())

    def test_a_card_elsewhere_is_as_before(self, app, world):
        _response, soup = fetch(app, f"/post/{world['post'].id}", world['member'])
        assert not soup.find('details', class_='m-side-fold')
        assert soup.find('section', class_='m-side-card').find('h2', class_='m-side-title', recursive=False)

    def test_the_cards_and_their_script_are_styled_and_loaded(self, app, world):
        sheet = css(app)
        assert '.m-side-summary { display: flex; align-items: center; gap: 0.5rem; min-height: var(--m-target);' in sheet
        _response, soup = fetch(app, '/', world['member'])
        assert soup.find('script', src=lambda v: v and 'modern_chrome.js' in v)
