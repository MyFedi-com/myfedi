"""The smaller features classic has, in the modern UI: quote cards, reactions, translation, the AI check, markdown
source, flair, hover cards, the admin's charts, the settings search and font size, and the compose editor's tools.
"""
import math
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup
from flask import g

from app import db
from app.models import Language
from app.post.routes import _ai_verdict
from tests.conftest import forget_login
from tests.factories import make_post, make_post_reply
from tests.test_admin_site_profile import csrf, login
from tests.test_modern_ui_pages import build_world, fetch, is_ported

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session):
    return build_world()


@pytest.fixture
def quoting(world):
    """A second post in the community whose body quotes the first."""
    target = world['post']
    post = make_post(world['community'], world['member'], 'https://test.piefed.local/post/2', title='A REPLY POST')
    post.body_html = '<p>see this</p>'
    post.quote_ap_id = target.ap_id
    db.session.commit()
    g.pop('quote_targets', None)
    return post


class TestQuoteCards:
    """The card shown for a post that another post or comment quotes."""
    def test_the_post_page_shows_a_card(self, app, world, quoting):
        response, soup = fetch(app, f'/post/{quoting.id}')
        assert response.status_code == 200 and is_ported(soup)
        card = soup.find('blockquote', class_='m-quote')
        assert card.find('a', class_='m-quote-text')['href'] == f"/post/{world['post'].id}"
        assert card.find('a', href=f"/u/{world['member'].link()}")
        assert card.find('time')

    def test_an_unknown_target_is_a_plain_link(self, app, world, quoting):
        quoting.quote_ap_id = 'https://nowhere.test/1'
        db.session.commit()
        _response, soup = fetch(app, f'/post/{quoting.id}')
        line = soup.find('p', class_='m-quote-line')
        assert line.find('a')['href'] == 'https://nowhere.test/1' and 'nofollow' in line.find('a')['rel']
        assert not soup.find('blockquote', class_='m-quote')

    def test_a_post_quoting_nothing_shows_none(self, app, world):
        _response, soup = fetch(app, f"/post/{world['post'].id}")
        assert not soup.find(class_='m-quote')

    def test_a_feed_card_shows_it_unless_a_warning_hides_the_body(self, app, world, quoting):
        _response, soup = fetch(app, '/home/new/all', world['member'])
        assert soup.find('article', id=f'post_{quoting.id}').find('blockquote', class_='m-quote')
        quoting.content_warning = 'spoilers'
        db.session.commit()
        _response, soup = fetch(app, '/home/new/all', world['member'])
        assert not soup.find('article', id=f'post_{quoting.id}').find(class_='m-quote')

    def test_a_comment_shows_what_it_quotes(self, app, world):
        reply = make_post_reply(world['post'], world['member'], 'quoting')
        reply.body_html = '<p>quoting</p>'
        reply.quote_ap_id = 'https://nowhere.test/2'
        db.session.commit()
        _response, soup = fetch(app, f"/post/{world['post'].id}")
        comment = soup.find('li', id=f'comment_{reply.id}')
        assert comment.find('p', class_='m-quote-line')


class TestSettingsScripts:
    """What pages draw for their scripts: the settings page's search and text size, and the script that fits menus in
    the window. Also the settings page's layout.
    """
    def test_the_search_box_and_size_buttons_wait_for_their_scripts(self, app, world):
        response, soup = fetch(app, '/user/settings', world['member'])
        assert response.status_code == 200 and is_ported(soup)
        search = soup.find(class_='settings_search')
        assert search.has_attr('hidden') and search.find('input', type='search', id='settings-search')
        assert not search.find('input').has_attr('name')   # never sent with the form
        assert search.find(attrs={'aria-live': 'polite'})['data-many'] == '{n} settings match.'
        sizes = soup.find(class_='font_size')
        assert sizes.has_attr('hidden') and sizes.find_parent('section')['id'] == 'appearance'
        assert [b['data-step'] for b in sizes.find_all('button')] == ['-1', '1', '0']
        assert all(b['type'] == 'button' for b in sizes.find_all('button'))
        assert sizes.find(attrs={'aria-live': 'polite'})['data-template'] == 'Text size: {n}%'
        scripts = [s['src'].split('?')[0] for s in soup.find_all('script', type='module')]
        assert '/static/js/settings_search.js' in scripts and '/static/js/font_size.js' in scripts
        nonce = soup.find('script', src=lambda v: v and 'font_size.js' in v)['nonce']
        assert nonce

    @pytest.mark.parametrize('path', ['/', '/u/member', '/post/1'])
    def test_pages_with_action_menus_load_the_script_that_keeps_them_inside_the_window(self, app, world, path):
        """menu_fit.js moves an open More actions panel back inside the window; every modern page loads it."""
        response, soup = fetch(app, path, world['member'])
        assert response.status_code == 200 and is_ported(soup)
        assert soup.find('details', class_='m-menu')
        script = soup.find('script', src=lambda v: v and '/static/js/menu_fit.js' in v)
        assert script['type'] == 'module' and script['nonce']

    def test_the_page_takes_the_full_width_and_its_sections_flow_in_columns(self, app, world):
        """The page is not held to the reading column, and the sections sit together in the box the stylesheet flows
        into columns, in their reading order; the search box, section links and Save stay outside it.
        """
        response, soup = fetch(app, '/user/settings', world['member'])
        assert 'm-column-full' in soup.find('h1').parent['class']
        flow = soup.find(class_='m-settings-sections')
        assert [s['id'] for s in flow.find_all('section', recursive=False)] == ['privacy', 'feed', 'appearance', 'email', 'time']
        assert not flow.find(class_='settings_search') and not flow.find('button', type='submit')
        assert flow.parent.name == 'form'


MODERN = {'HX-Request': 'true', 'X-PF-UI': 'modern'}
CLASSIC = {'HX-Request': 'true'}


def signed_in(app, user):
    """A client for `user` and its CSRF token."""
    forget_login()
    client = app.test_client()
    login(client, user)
    g.pop('csrf_token', None)   # generate_csrf caches its token in g, and the test's app context outlives a request
    return client, csrf(app, client)


def soup_of(response):
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser')


@pytest.fixture
def languages(world):
    """The member reads English; the post and a comment on it are in French."""
    english = Language.query.filter_by(code='en').first() or Language(code='en', name='English')
    french = Language.query.filter_by(code='fr').first() or Language(code='fr', name='French')
    db.session.add_all([english, french])
    db.session.commit()
    world['member'].language_id = english.id
    world['post'].language_id = french.id
    world['post'].body = 'où **commencer**'
    reply = make_post_reply(world['post'], world['member'], 'une réponse ' * 12)
    reply.body_html = '<p>une réponse</p>'
    reply.language_id = french.id
    db.session.commit()
    world['reply'] = reply
    return world


def menu(app, world, path, headers=None):
    """The options menu at `path` as the member gets it."""
    client, _token = signed_in(app, world['member'])
    forget_login()
    return soup_of(client.get(path, headers=headers or {}))


class TestScriptOnlyMenuItems:
    """Translate, the AI check and markdown source need htmx, so they are only in the menu htmx fetched."""

    @pytest.fixture(autouse=True)
    def services(self, app, monkeypatch):
        """Both services are configured, so the items may be offered."""
        monkeypatch.setitem(app.config, 'TRANSLATE_ENDPOINT', 'http://lt.test')
        monkeypatch.setitem(app.config, 'DETECT_AI_ENDPOINT', 'https://ai.example/x')

    @staticmethod
    def moderate(world):
        """Make the member a moderator of their communities."""
        from app.models import CommunityMember
        CommunityMember.query.filter_by(user_id=world['member'].id).update({'is_moderator': True})
        db.session.commit()

    def test_the_post_page_menu_offers_all_three(self, app, languages):
        post = languages['post']
        self.moderate(languages)
        soup = menu(app, languages, f'/post/{post.id}/True/options_menu', MODERN)
        buttons = {b.get_text(strip=True): b for b in soup.find_all('button', type='button')}
        assert buttons['Translate']['hx-post'] == f'/post/{post.id}/translate'
        assert buttons['Translate']['hx-target'] == f'#m-post-body-{post.id}'
        assert buttons['Written by AI?']['hx-target'] == '#ai_check_result'
        assert buttons['View markdown source']['hx-get'] == f'/post/{post.id}/source/show'

    def test_a_card_menu_translates_the_title_alone(self, app, languages):
        post = languages['post']
        soup = menu(app, languages, f'/post/{post.id}/options_menu', MODERN)
        translate = soup.find('button', string='Translate')
        assert translate['hx-post'] == f'/post_teaser/{post.id}/translate'
        assert translate['hx-target'] == f'#post_title_{post.id}' and translate['hx-swap'] == 'outerHTML'
        assert not soup.find('button', string='Written by AI?') and not soup.find('button', string='View markdown source')

    def test_a_member_who_does_not_moderate_is_not_offered_the_ai_check(self, app, languages):
        soup = menu(app, languages, f"/post/{languages['post'].id}/True/options_menu", MODERN)
        assert not soup.find('button', string='Written by AI?') and soup.find('button', string='Translate')

    def test_the_menu_page_without_scripts_has_none_of_them(self, app, languages):
        post, reply = languages['post'], languages['reply']
        for path in (f'/post/{post.id}/True/options_menu', f'/post/{post.id}/comment/{reply.id}/options_menu'):
            soup = menu(app, languages, path)
            assert soup.find('h1') and not soup.find('button', type='button', attrs={'hx-target': True})

    def test_nothing_to_translate_offers_no_translation(self, app, languages):
        languages['post'].language_id = languages['member'].language_id
        db.session.commit()
        soup = menu(app, languages, f"/post/{languages['post'].id}/True/options_menu", MODERN)
        assert not soup.find('button', string='Translate')

    def test_the_comment_menu_offers_all_three(self, app, languages):
        post, reply = languages['post'], languages['reply']
        self.moderate(languages)
        soup = menu(app, languages, f'/post/{post.id}/comment/{reply.id}/options_menu', MODERN)
        buttons = {b.get_text(strip=True): b for b in soup.find_all('button', type='button')}
        assert buttons['Translate']['hx-target'] == f'#m-comment-body-{reply.id}'
        assert buttons['Written by AI?']['hx-target'] == f'#post_reply_ai_check_{reply.id}'
        assert buttons['View markdown source']['hx-get'] == f'/post/{post.id}/comment/{reply.id}/source/show'

    def test_a_short_comment_is_not_offered_the_ai_check(self, app, languages):
        languages['reply'].body = 'short'
        db.session.commit()
        self.moderate(languages)
        soup = menu(app, languages, f"/post/{languages['post'].id}/comment/{languages['reply'].id}/options_menu", MODERN)
        assert not soup.find('button', string='Written by AI?')
        assert soup.find('button', string='Translate')

    def test_the_pages_have_the_targets(self, app, languages):
        post, reply = languages['post'], languages['reply']
        _response, soup = fetch(app, f'/post/{post.id}', languages['member'])
        assert soup.find(id=f'm-post-body-{post.id}') and soup.find(id='ai_check_result')['aria-live'] == 'polite'
        assert soup.find(id=f'm-comment-body-{reply.id}') and soup.find(id=f'post_reply_ai_check_{reply.id}')
        _response, soup = fetch(app, '/home/new/all', languages['member'])
        assert soup.find(id=f'post_preview_{post.id}') and soup.find('a', id=f'post_title_{post.id}')


def fake_translation(text, source, target):
    """Stands in for LibreTranslate: the text with its target language in front."""
    return f'[{target}]{text}'


class TestTranslate:
    """The answers of the translate routes, with the service faked."""
    @pytest.fixture(autouse=True)
    def endpoint(self, app, monkeypatch):
        """A translation service is configured."""
        monkeypatch.setitem(app.config, 'TRANSLATE_ENDPOINT', 'http://lt.test')

    def post(self, app, world, path, headers):
        """Post to a translate route as the member."""
        client, token = signed_in(app, world['member'])
        with patch('app.post.routes.libretranslate_string', side_effect=fake_translation):
            return client.post(path, data={'csrf_token': token}, headers=headers)

    def test_a_post_on_its_page(self, app, languages):
        post = languages['post']
        post.title = 'le <b>titre</b>'
        db.session.commit()
        soup = soup_of(self.post(app, languages, f'/post/{post.id}/translate', MODERN))
        heading = soup.find('h1', id='post_heading')
        assert heading['hx-swap-oob'] == 'true' and heading.get_text() == '[en]le <b>titre</b>' and not heading.find('b')
        assert str(soup.find('div', lang='en')) == '<div lang="en">[en]<p>where do I start</p></div>'   # sanitised html
        assert soup.find('p', string='Machine translated')

    def test_a_card(self, app, languages):
        post = languages['post']
        soup = soup_of(self.post(app, languages, f'/post_teaser/{post.id}/translate', MODERN))
        link = soup.find('a', id=f'post_title_{post.id}')
        assert link.get_text() == '[en]THE BENCH' and link['lang'] == 'en'
        preview = soup.find('div', id=f'post_preview_{post.id}')
        assert preview['hx-swap-oob'] == 'true' and 'm-post-preview' in preview['class']

    def test_a_card_with_no_title_and_no_body(self, app, languages):
        post = languages['post']
        post.title = ''
        post.body_html = None
        db.session.commit()
        with patch('app.post.routes.libretranslate_string', return_value=''):
            client, token = signed_in(app, languages['member'])
            soup = soup_of(client.post(f'/post_teaser/{post.id}/translate', data={'csrf_token': token}, headers=MODERN))
        assert soup.find('a').get_text() == f"Post by {languages['member'].display_name()}"
        assert not soup.find('div')

    def test_a_comment(self, app, languages):
        reply = languages['reply']
        soup = soup_of(self.post(app, languages, f'/post_reply/{reply.id}/translate', MODERN))
        assert soup.find('div', lang='en').get_text() == '[en]une réponse'

    def test_classic_answers_are_as_they_were(self, app, languages):
        post, reply = languages['post'], languages['reply']
        html = self.post(app, languages, f'/post/{post.id}/translate', CLASSIC).get_data(as_text=True)
        assert html == ('<div class="post_body">[en]<p>where do I start</p></div>'
                        '<h1 class="mt-2 post_title" hx-swap-oob="outerHTML:h1.post_title">[en]THE BENCH</h1>')
        html = self.post(app, languages, f'/post_reply/{reply.id}/translate', CLASSIC).get_data(as_text=True)
        assert html == '<div class="col-12 pr-0" lang="en">[en]<p>une réponse</p></div>'
        html = self.post(app, languages, f'/post_teaser/{post.id}/translate', CLASSIC).get_data(as_text=True)
        assert html == (f'<h3><a href="{post.slug or "/post/" + str(post.id)}" class="post_teaser_title_a">[en]THE BENCH</a></h3>'
                        f'<div id="post_preview_{post.id}" hx-swap-oob="innerHTML">[en]<p>where do I start</p></div>')


class TestAiVerdict:
    """`ai_verdict`: any answer not of the documented shape is no verdict."""
    @pytest.mark.parametrize('answer', [None, [], 'ai', {}, {'detection_result': 'ai'}, {'confidence': 0.5},
                                        {'detection_result': 3, 'confidence': 0.5},
                                        {'detection_result': 'ai', 'confidence': '0.5'},
                                        {'detection_result': 'ai', 'confidence': True},
                                        {'detection_result': 'ai', 'confidence': math.nan},
                                        {'detection_result': 'ai', 'confidence': math.inf}])
    def test_an_answer_of_another_shape_is_no_verdict(self, answer):
        assert _ai_verdict(answer) is None

    def test_a_verdict(self):
        assert _ai_verdict({'detection_result': 'ai', 'confidence': 0.934}) == {'result': 'ai', 'ai': True, 'percent': 93}
        assert _ai_verdict({'detection_result': 'human', 'confidence': 1}) == {'result': 'human', 'ai': False, 'percent': 100}


_DETECTORS = []   # this module's own patchers, stopped by TestAiCheck's fixture


def detector(answer=None, status=200, not_json=False):
    """Patch the request to the AI detector to answer this; TestAiCheck's fixture undoes it."""
    patcher = patch('app.post.routes.get_request')
    _DETECTORS.append(patcher)
    fetched = patcher.start()
    fetched.return_value.status_code = status
    if not_json:
        fetched.return_value.json.side_effect = ValueError('not json')
    else:
        fetched.return_value.json.return_value = answer
    return fetched


class TestAiCheck:
    """The AI check's routes for a post and a comment, in classic's fragment and the modern one."""
    @pytest.fixture(autouse=True)
    def endpoint(self, app, monkeypatch):
        """A detector is configured, and the patches a test made with `detector` are undone."""
        monkeypatch.setitem(app.config, 'DETECT_AI_ENDPOINT', 'https://ai.example/x')
        yield
        # Not patch.stopall(): it stops every patcher in the process, respx's session-wide httpcore mock among them, and
        # later tests in the worker would then make real requests
        while _DETECTORS:
            _DETECTORS.pop().stop()

    def check(self, app, world, path, headers=CLASSIC):
        """Post to a check route as the member; the answer's HTML."""
        client, token = signed_in(app, world['member'])
        return client.post(path, data={'csrf_token': token}, headers=headers).get_data(as_text=True)

    def test_a_post_with_its_link(self, app, languages):
        detector({'detection_result': 'ai', 'confidence': 0.9, 'attachment': {'detection_result': 'human', 'confidence': 0.2}})
        html = self.check(app, languages, f"/post/{languages['post'].id}/check_ai")
        assert html == (f'<div class="w-100 alert alert-warning">Post: AI <a href="#" hx-post="/post/{languages["post"].id}/set_ai">'
                        'Set AI flag on this post</a><br>90% confident</div>'
                        '<div class="w-100 alert alert-success">Link: HUMAN<br>20% confident</div>')

    def test_a_malformed_link_verdict_is_left_out(self, app, languages):
        detector({'detection_result': 'human', 'confidence': 0.1, 'attachment': 'what'})
        html = self.check(app, languages, f"/post/{languages['post'].id}/check_ai")
        assert html == '<div class="w-100 alert alert-success">Post: HUMAN<br>10% confident</div>'

    def test_blocked(self, app, languages):
        detector({'detection_result': 'none'})
        assert self.check(app, languages, f"/post/{languages['post'].id}/check_ai") == \
            '<div class="w-100 alert alert-success">Detection blocked</div>'

    @pytest.mark.parametrize('kind', ['shape', 'json'])
    def test_an_answer_of_another_shape_is_quiet(self, app, languages, kind):
        detector({'detection_result': ['ai']}) if kind == 'shape' else detector(not_json=True)
        assert self.check(app, languages, f"/post/{languages['post'].id}/check_ai") == ''
        assert self.check(app, languages, f"/post_reply/{languages['reply'].id}/check_ai") == ''

    def test_a_comment_verdict_is_escaped(self, app, languages):
        """The detector's words go into the page's HTML, so they are escaped."""
        detector({'detection_result': '<img src=x onerror=alert(1)>', 'confidence': 0.5})
        html = self.check(app, languages, f"/post_reply/{languages['reply'].id}/check_ai")
        assert '<img' not in html and '&lt;IMG SRC=X ONERROR=ALERT(1)&gt;' in html
        assert html.startswith('<div class="w-100 mb-0 mt-2 alert alert-success">')

    def test_a_comment_with_no_body_is_too_short(self, app, languages):
        languages['reply'].body = None
        db.session.commit()
        assert self.check(app, languages, f"/post_reply/{languages['reply'].id}/check_ai") == 'Body text is too short to be sure.'

    def test_modern(self, app, languages):
        post = languages['post']
        detector({'detection_result': 'ai', 'confidence': 0.9, 'attachment': {'detection_result': 'human', 'confidence': 0.2}})
        soup = BeautifulSoup(self.check(app, languages, f'/post/{post.id}/check_ai', MODERN), 'html.parser')
        notices = soup.find_all('div', class_='m-notice')
        assert 'm-notice-warning' in notices[0]['class'] and 'm-notice-success' in notices[1]['class']
        assert notices[0].find('p').get_text() == 'Post: AI, 90% confident'
        assert notices[0].find('button')['hx-post'] == f'/post/{post.id}/set_ai'
        assert notices[1].find('p').get_text() == 'Link: HUMAN, 20% confident' and not notices[1].find('button')
        detector({'detection_result': 'none'})
        soup = BeautifulSoup(self.check(app, languages, f'/post/{post.id}/check_ai', MODERN), 'html.parser')
        assert soup.find('p', class_='m-notice-info')
        detector({'detection_result': 'human', 'confidence': 0.3})
        soup = BeautifulSoup(self.check(app, languages, f"/post_reply/{languages['reply'].id}/check_ai", MODERN), 'html.parser')
        assert soup.find('p').get_text() == 'HUMAN, 30% confident'


class TestMarkdownSource:
    """The fragments that swap a post or comment for its markdown and back."""
    def get(self, app, world, path):
        """The modern fragment at `path` as the member gets it."""
        client, _token = signed_in(app, world['member'])
        return soup_of(client.get(path, headers=MODERN))

    def test_a_post_shows_its_source_and_goes_back(self, app, languages):
        post = languages['post']
        soup = self.get(app, languages, f'/post/{post.id}/source/show')
        assert soup.find('div', class_='m-source').find('code').get_text() == 'où **commencer**'
        back = soup.find('button')
        assert back['hx-get'] == f'/post/{post.id}/source/hide' and back['hx-target'] == f'#m-post-body-{post.id}'
        soup = self.get(app, languages, f'/post/{post.id}/source/hide')
        assert soup.find('p').get_text() == 'where do I start' and not soup.find('button')

    def test_a_comment_shows_its_source_and_goes_back(self, app, languages):
        post, reply = languages['post'], languages['reply']
        soup = self.get(app, languages, f'/post/{post.id}/comment/{reply.id}/source/show')
        assert soup.find('code').get_text().startswith('une réponse')
        assert soup.find('button')['hx-target'] == f'#m-comment-body-{reply.id}'
        soup = self.get(app, languages, f'/post/{post.id}/comment/{reply.id}/source/hide')
        assert soup.find('p').get_text() == 'une réponse'


class TestReactions:
    """The reactions block under a post or comment, and the picker's list of emoji."""
    def test_a_member_gets_a_picker_that_works_without_scripts(self, app, world):
        post = world['post']
        _response, soup = fetch(app, f'/post/{post.id}', world['member'])
        block = soup.find('div', id=f'm-reactions-post-{post.id}')
        picker = block.find('details', class_='m-react')
        assert picker.find('summary')['aria-label'] == 'Add a reaction'
        form = picker.find('form')
        assert form['method'] == 'post' and form['action'] == f'/post/{post.id}/emoji_set'
        assert form['hx-target'] == f'#m-reactions-post-{post.id}' and form.find('input', attrs={'name': 'back'})
        buttons = form.find('div', class_='m-emoji-grid').find_all('button')
        assert len(buttons) == 24 and all(b['type'] == 'submit' and b['name'] == 'emoji' for b in buttons)
        assert buttons[0]['value'] == '👍'
        assert form.find('div', attrs={'hx-get': f'/post/{post.id}/emoji_list'})['hx-trigger'] == 'toggle from:closest details once'

    def test_a_visitor_sees_reactions_without_buttons(self, app, world):
        post = world['post']
        post.emoji_reactions = [{'token': '🎉', 'url': '', 'count': 2, 'authors': ['a', 'b']}]
        db.session.commit()
        _response, soup = fetch(app, f'/post/{post.id}')
        block = soup.find('div', id=f'm-reactions-post-{post.id}')
        assert block.find('span', class_='m-reaction').get_text(' ', strip=True) == '🎉 2'
        assert not block.find('button') and not block.find('details')

    def test_a_comment_has_its_own_block(self, app, world):
        reply = make_post_reply(world['post'], world['member'], 'hi')
        reply.emoji_reactions = [{'token': ':blob:', 'url': 'https://e.test/blob.png', 'count': 1, 'authors': ['member']}]
        db.session.commit()
        _response, soup = fetch(app, f"/post/{world['post'].id}", world['member'])
        block = soup.find('div', id=f'm-reactions-comment-{reply.id}')
        mine = block.find('button', class_='m-reaction')
        assert mine['value'] == ':blob:' and mine['aria-pressed'] == 'true' and mine.find('img')['alt'] == ':blob:'
        assert block.find('form', class_='m-react-panel')['action'] == f'/comment/{reply.id}/emoji_set'

    def test_low_bandwidth_shows_none(self, app, world):
        post = world['post']
        post.emoji_reactions = [{'token': '🎉', 'url': '', 'count': 2, 'authors': ['a', 'b']}]
        db.session.commit()
        forget_login()
        client = app.test_client()
        login(client, world['member'])
        client.set_cookie('low_bandwidth', '1', domain='test.piefed.local')
        soup = soup_of(client.get(f'/post/{post.id}'))
        assert not soup.find('div', id=f'm-reactions-post-{post.id}')

    def test_a_visitor_on_a_post_without_reactions_gets_no_block(self, app, world):
        _response, soup = fetch(app, f"/post/{world['post'].id}")
        assert not soup.find('div', class_='m-reacting')

    @pytest.mark.parametrize('kind', ['post', 'comment'])
    def test_reacting_answers_with_the_block_or_goes_back(self, app, world, kind):
        item = world['post'] if kind == 'post' else make_post_reply(world['post'], world['member'], 'hi')
        db.session.commit()
        client, token = signed_in(app, world['member'])
        url = f'/{kind}/{item.id}/emoji_set'
        soup = soup_of(client.post(url, data={'csrf_token': token, 'emoji': '🎉'}, headers=MODERN))
        block = soup.find('div', id=f'm-reactions-{kind}-{item.id}')
        assert block.find('button', class_='m-reaction', value='🎉')['aria-pressed'] == 'true'
        response = client.post(url, data={'csrf_token': token, 'emoji': '🚀', 'back': '1'},
                               headers={'Referer': f"http://test.piefed.local/post/{world['post'].id}"})
        assert response.status_code == 302 and response.headers['Location'].endswith(f"/post/{world['post'].id}")
        classic = client.post(url, data={'csrf_token': token, 'emoji': '👍'}, headers=CLASSIC).get_data(as_text=True)
        assert 'message_reactions' in classic
        mine = BeautifulSoup(classic, 'html.parser').find('div', class_='message_reaction')
        assert 'reacted' in mine['class']

    def test_the_favourite_emoji_list(self, app, world):
        """The picker's fragment is the member's favourites, not every emoji."""
        from app.emoji_favourites import add_favourite
        from app.models import Emoji
        blob = Emoji(token=':blob:', url='https://e.test/blob.png', category='custom', aliases='', instance_id=1)
        db.session.add_all([blob, Emoji(token=':other:', url='https://e.test/o.png', category='custom', aliases='',
                                        instance_id=1)])
        db.session.commit()
        add_favourite(world['member'].id, blob.id)
        client, _token = signed_in(app, world['member'])
        soup = soup_of(client.get(f"/post/{world['post'].id}/emoji_list", headers=MODERN))
        buttons = soup.find('div', class_='m-emoji-grid').find_all('button')
        assert [b['value'] for b in buttons] == [':blob:']
        assert buttons[0].find('img')['src'] == 'https://e.test/blob.png'

    def test_no_favourites_is_only_the_settings_link(self, app, world):
        client, _token = signed_in(app, world['member'])
        soup = soup_of(client.get(f"/post/{world['post'].id}/emoji_list", headers=MODERN))
        assert soup.find('button') is None
        assert soup.find('a')['href'] == '/user/settings/emoji'

    @pytest.mark.parametrize('kind', ['post', 'comment'])
    def test_an_overlong_emoji_is_refused_not_a_500(self, app, world, kind):
        """The vote tables' emoji column holds 50 characters; a longer one is refused before the database sees it."""
        item = world['post'] if kind == 'post' else make_post_reply(world['post'], world['member'], 'hi')
        db.session.commit()
        client, token = signed_in(app, world['member'])
        response = client.post(f'/{kind}/{item.id}/emoji_set', data={'csrf_token': token, 'emoji': 'x' * 51},
                               headers=MODERN)
        assert response.status_code == 400
        fifty = client.post(f'/{kind}/{item.id}/emoji_set', data={'csrf_token': token, 'emoji': 'x' * 50}, headers=MODERN)
        assert fifty.status_code == 200


@pytest.fixture
def flairs(world):
    """Two flairs of the community, 'question' and 'solved'."""
    from app.models import CommunityFlair
    found = [CommunityFlair(community_id=world['community'].id, flair=name, text_color='#000', background_color='#ff0')
             for name in ('question', 'solved')]
    db.session.add_all(found)
    db.session.commit()
    return found


class TestFlair:
    """The flair and labels chooser: who is offered it, and where saving goes."""
    def test_the_author_is_offered_the_chooser_in_the_menu_and_the_page_without_scripts(self, app, world):
        post = world['post']
        soup = menu(app, world, f'/post/{post.id}/options_menu', MODERN)
        chooser = soup.find('button', string='Flair and labels')
        assert chooser['hx-get'] == f'/post/{post.id}/get_flair' and chooser['hx-target'] == f'#m-flair-{post.id}'
        assert not soup.find('a', string='Set flair')
        soup = menu(app, world, f'/post/{post.id}/options_menu')
        assert soup.find('a', string='Set flair')['href'] == f'/post/{post.id}/set_flair'

    def test_someone_else_is_offered_neither(self, app, world):
        from tests.factories import make_user
        other = make_user(world['member'].instance, 'other', local=True)
        other.verified = True
        db.session.commit()
        client, _token = signed_in(app, other)
        soup = soup_of(client.get(f"/post/{world['post'].id}/options_menu", headers=MODERN))
        assert not soup.find('button', string='Flair and labels') and not soup.find('a', string='Set flair')

    @pytest.mark.usefixtures('nsfw_shown')
    def test_the_chooser(self, app, world, flairs):
        post = world['post']
        post.flair.append(flairs[1])
        post.nsfw = True
        db.session.commit()
        client, _token = signed_in(app, world['member'])
        soup = soup_of(client.get(f'/post/{post.id}/get_flair', headers=MODERN))
        form = soup.find('form', class_='m-flair-form')
        assert form['hx-post'] == f'/post/{post.id}/set_flair' and form['hx-target'] == f'#post_{post.id}'
        boxes = {box['name']: box.has_attr('checked') for box in form.find_all('input', type='checkbox')}
        assert boxes == {f'flair-{flairs[0].id}': False, f'flair-{flairs[1].id}': True, 'nsfw': True, 'nsfl': False,
                         'ai_generated': False}
        assert [legend.get_text() for legend in form.find_all('legend')] == ['Flair', 'Labels']

    def test_a_community_without_flair_still_offers_the_labels(self, app, world):
        client, _token = signed_in(app, world['member'])
        soup = soup_of(client.get(f"/post/{world['post'].id}/get_flair", headers=MODERN))
        assert [legend.get_text() for legend in soup.find_all('legend')] == ['Labels']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_saving_on_a_card_answers_with_the_modern_card(self, app, world, flairs):
        post = world['post']
        client, token = signed_in(app, world['member'])
        headers = dict(MODERN, **{'HX-Current-Url': 'http://test.piefed.local/', 'X-CSRFToken': token})
        response = client.post(f'/post/{post.id}/set_flair', data={f'flair-{flairs[0].id}': str(flairs[0].id), 'nsfl': '1'},
                               headers=headers)
        card = soup_of(response).find('article', id=f'post_{post.id}')
        assert 'm-post' in card['class'] and card.find('a', class_='m-flair').get_text() == 'question'
        db.session.refresh(post)
        assert post.nsfl and not post.nsfw and [f.flair for f in post.flair] == ['question']

    @pytest.mark.usefixtures('nsfw_shown')
    def test_saving_on_the_post_page_reloads_it(self, app, world):
        post = world['post']
        client, token = signed_in(app, world['member'])
        headers = dict(MODERN, **{'HX-Current-Url': f'http://test.piefed.local/post/{post.id}', 'X-CSRFToken': token})
        response = client.post(f'/post/{post.id}/set_flair', data={'nsfw': '1'}, headers=headers)
        assert response.headers['HX-Redirect'] == f'http://test.piefed.local/post/{post.id}'

    @pytest.mark.parametrize('field', ['flair-abc', 'flair-99999999999', 'flair--1', 'flair-0', 'flair-٣', 'flair-'])
    def test_a_field_that_names_no_flair_is_ignored_not_a_500(self, app, world, flairs, field):
        """The name of a form field is the sender's choice, so only a whole number in the column's range is looked up.
        """
        post = world['post']
        client, token = signed_in(app, world['member'])
        headers = dict(MODERN, **{'HX-Current-Url': 'http://test.piefed.local/', 'X-CSRFToken': token})
        response = client.post(f'/post/{post.id}/set_flair', data={field: '1', f'flair-{flairs[1].id}': '1'}, headers=headers)
        assert response.status_code == 200
        db.session.refresh(post)
        assert [f.flair for f in post.flair] == ['solved']


class TestHovercards:
    """The card about a person that opens from their name."""
    def test_every_name_carries_an_empty_card_that_loads_on_hover(self, app, world):
        member, post = world['member'], world['post']
        _response, soup = fetch(app, f'/post/{post.id}')
        card = soup.find('span', class_='m-hovercard')
        assert card['hx-get'] == f'/user/{member.id}/preview' and card.get_text() == ''
        assert card['hx-trigger'] == 'mouseenter from:closest .m-name delay:500ms once'
        assert card.find_parent('span', class_='m-name')
        script = soup.find('script', src=lambda v: v and 'hovercard.js' in v)
        assert script['type'] == 'module' and script['nonce']

    def test_low_bandwidth_has_none(self, app, world):
        forget_login()
        client = app.test_client()
        client.set_cookie('low_bandwidth', '1', domain='test.piefed.local')
        soup = soup_of(client.get(f"/post/{world['post'].id}"))
        assert not soup.find('span', class_='m-hovercard')

    def test_a_visitor_sees_the_facts_and_no_actions(self, app, world):
        member = world['member']
        member.about_html = '<p>I build benches</p>'
        db.session.commit()
        forget_login()
        soup = soup_of(app.test_client().get(f'/user/{member.id}/preview', headers=MODERN))
        body = soup.find('span', class_='m-hovercard-body')
        assert body['role'] == 'group' and body['aria-label'] == member.display_name()
        assert body.find('a', class_='m-hovercard-name')['href'] == f'/u/{member.link()}'
        assert 'Posts: ' in body.get_text()
        assert not body.find(class_='m-hovercard-bio')   # a new account's bio is for members only, as on the profile
        client, _token = signed_in(app, world['member'])
        member_view = soup_of(client.get(f'/user/{member.id}/preview', headers=MODERN))
        assert member_view.find(class_='m-hovercard-bio').get_text() == 'I build benches'
        assert not body.find('form') and not body.find('h1')
        assert body.find('a', string='View profile')

    def test_a_member_can_follow_and_note(self, app, world):
        from tests.factories import make_user
        other = make_user(world['member'].instance, 'other', local=True)
        other.verified = True
        db.session.commit()
        client, _token = signed_in(app, other)
        soup = soup_of(client.get(f"/user/{world['member'].id}/preview", headers=MODERN))
        assert soup.find('form')['action'] == f"/u/{world['member'].link()}/follow"
        assert soup.find('button', string='Follow') and soup.find('a', string='Edit note')

    def test_someone_looking_at_themselves_gets_no_actions(self, app, world):
        client, _token = signed_in(app, world['member'])
        soup = soup_of(client.get(f"/user/{world['member'].id}/preview", headers=MODERN))
        assert not soup.find('form') and not soup.find('a', string='Edit note')

    def test_an_admin_sees_votes_and_activity(self, app, world):
        from app.models import User
        founder = User.query.filter_by(user_name='founder').one()
        founder.verified = True
        world['member'].reputation = 7
        db.session.commit()
        client, _token = signed_in(app, founder)
        text = soup_of(client.get(f"/user/{world['member'].id}/preview", headers=MODERN)).get_text()
        assert 'Votes: ' in text and 'Reputation: 7' in text


class TestPatternCharts:
    """The hourly charts of posts, comments and votes an admin sees on a profile."""
    def admin_view(self, app, world):
        """The member's profile as user 1 sees it."""
        from app.models import User
        founder = User.query.filter_by(user_name='founder').one()
        founder.verified = True
        db.session.commit()
        client, _token = signed_in(app, founder)
        return soup_of(client.get(f"/u/{world['member'].link()}"))

    def test_an_admin_sees_the_three_charts_as_bars_and_tables(self, app, world):
        member = world['member']
        make_post_reply(world['post'], member, 'hi')
        member.post_count, member.post_reply_count = 1, 1
        db.session.commit()
        soup = self.admin_view(app, world)
        for section_id, unit in (('posting_pattern', 'Posts'), ('comment_pattern', 'Comments'), ('voting_pattern', 'Votes')):
            section = soup.find('section', id=section_id)
            bars = section.find('div', class_='m-chart')
            assert bars['aria-hidden'] == 'true' and len(bars.find_all('span', class_='m-chart-bar')) == 24
            table = section.find('details').find('table')
            assert [th.get_text() for th in table.find('thead').find_all('th')] == ['Hour of day', unit]
            rows = table.find('tbody').find_all('tr')
            assert len(rows) == 24 and rows[0].find('th').get_text() == '00:00'
        posting = soup.find('section', id='posting_pattern').find_all('span', class_='m-chart-bar')
        assert sum('--m-bar: 100.0%' in bar['style'] for bar in posting) == 1   # the busiest hour is the full height
        voting = soup.find('section', id='voting_pattern').find_all('span', class_='m-chart-bar')
        assert all(bar['style'] == '--m-bar: 0%' for bar in voting)   # no votes: no division by zero

    def test_someone_with_nothing_posted_gets_only_the_votes(self, app, world):
        world['member'].post_count, world['member'].post_reply_count = 0, 0
        db.session.commit()
        soup = self.admin_view(app, world)
        assert not soup.find('section', id='posting_pattern') and not soup.find('section', id='comment_pattern')
        assert soup.find('section', id='voting_pattern')

    def test_a_member_sees_none(self, app, world):
        _response, soup = fetch(app, f"/u/{world['member'].link()}", world['member'])
        assert not soup.find(class_='m-chart')


class TestComposeTools:
    """The image picker and the markdown editor on the compose page."""
    def compose(self, app, world, cookies=(), path=None):
        """The compose page, or the one at `path`, as the member gets it with these cookies."""
        forget_login()
        client = app.test_client()
        login(client, world['member'])
        for name, value in cookies:
            client.set_cookie(name, value, domain='test.piefed.local')
        return soup_of(client.get(path or f"/community/{world['community'].link()}/submit/discussion"))

    def test_insert_image_waits_for_its_script(self, app, world):
        world['member'].markdown_editor = False
        db.session.commit()
        soup = self.compose(app, world)
        button = soup.find('button', attrs={'data-media-picker': 'body'})
        assert button.has_attr('hidden') and button['type'] == 'button'
        dialog = soup.find('dialog', id='m-media-dialog')
        assert dialog['aria-labelledby'] == 'm-media-dialog-title' and dialog['data-confirm-delete'] == 'Delete for good?'
        assert dialog.find('label', attrs={'for': 'm-media-alt'}) and dialog.find('label', attrs={'for': 'm-media-file'})
        assert dialog.find('ul', class_='m-media-list') and dialog.find(attrs={'aria-live': 'polite'})
        assert dialog.find_parent('form') is None   # so its buttons never send the post
        assert soup.find('script', src=lambda v: v and 'media_picker.js' in v)['type'] == 'module'
        assert not soup.find('script', src=lambda v: v and 'downarea.js' in v)
        assert not soup.find('textarea', attrs={'data-markdown-editor': True})

    def test_the_markdown_editor_when_the_member_chose_it(self, app, world):
        world['member'].markdown_editor = True
        db.session.commit()
        soup = self.compose(app, world)
        assert soup.find('textarea', id='body').has_attr('data-markdown-editor')
        assert soup.find('script', src=lambda v: v and 'downarea.js' in v)['nonce']
        assert soup.find('link', href=lambda v: v and 'downarea.css' in v)

    def test_low_bandwidth_has_neither(self, app, world):
        """On the edit page: creating a post passes low_bandwidth=False, as classic's route does."""
        world['member'].markdown_editor = True
        db.session.commit()
        soup = self.compose(app, world, cookies=[('low_bandwidth', '1')], path=f"/post/{world['post'].id}/edit")
        assert soup.find('form', class_='m-compose')
        assert not soup.find('dialog') and not soup.find(attrs={'data-media-picker': True})
        assert not soup.find('script', src=lambda v: v and ('media_picker.js' in v or 'downarea.js' in v))
        assert not soup.find('textarea', attrs={'data-markdown-editor': True})
