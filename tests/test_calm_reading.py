"""Calm reading (spec 2026-12-17-calm-reading-design.md): prose styles and footnotes, read posts dimmed, "You're caught
up" on the Community home, subscription levels, the notification badge, share to join, reading position and new
comments, and the calm reading style with collapsible side cards."""
import re
from pathlib import Path

import pytest

from app import db
from app.utils import markdown_to_html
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
