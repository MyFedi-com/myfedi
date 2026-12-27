"""The modern UI's foundations: which UI a request gets, the template step and the compatibility shell, the chrome,
switching, scores, and the settings pages.

The classic UI is the default unless a domain's settings say otherwise, and must not change: the golden page tests guard
that, and here a page with the modern UI off is checked to carry none of the modern markup.
"""
import json
import re
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from app import db, ui
from app.models import User, default_config
from app.storefront import clear_domain_cache
from tests.conftest import forget_login
from tests.factories import grant_permission, make_instance, make_user
from tests.test_admin_site_profile import csrf, login

pytestmark = pytest.mark.usefixtures('site')

REPO = Path(__file__).resolve().parent.parent
CONTACT = 'admin@example.com'   # the default domain's page needs one to save
HOST = 'test.piefed.local'   # the test config's SERVER_NAME: where the client sends cookies


@pytest.fixture
def people(app, db_session):
    """User 1 (who passes every permission check), a member, and a domain admin who is not user 1."""
    instance = make_instance('test.piefed.local', software='piefed')
    founder = make_user(instance, 'founder', local=True)
    member = make_user(instance, 'member', local=True)
    admin = make_user(instance, 'domainadmin', local=True)
    for user in (founder, member, admin):
        user.verified = True
    db.session.commit()
    grant_permission(admin, 'change instance settings')
    yield {'member': member, 'admin': admin}
    clear_domain_cache()


def configure(**values):
    """Set columns of the default domain's config, and drop the cached copy."""
    row = default_config()
    for name, value in values.items():
        setattr(row, name, value)
    db.session.commit()
    clear_domain_cache()


def client_for(app, user=None):
    """A client signed in as `user`, or a visitor's."""
    forget_login()
    client = app.test_client()
    if user is not None:
        login(client, user)
    return client


def page(client, path='/keyboard_shortcuts'):
    """The parsed page, which must answer 200."""
    forget_login()
    response = client.get(path)
    assert response.status_code == 200, response.status_code
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser')


def is_modern(soup) -> bool:
    """Whether the page is in the modern shell, compatibility pages included."""
    return 'm-ui' in (soup.html.get('class') or [])


class TestResolving:
    """The domain's default, the member's choice and the session override, and which of them wins."""
    def test_classic_is_the_default(self, app, people):
        assert not is_modern(page(client_for(app)))
        assert not is_modern(page(client_for(app, people['member'])))

    def test_the_domain_default_reaches_visitors_and_undecided_members(self, app, people):
        configure(default_ui='modern')
        assert is_modern(page(client_for(app)))
        assert is_modern(page(client_for(app, people['member'])))

    def test_an_unknown_domain_default_is_classic(self, app, people):
        configure(default_ui='fancy')
        assert not is_modern(page(client_for(app)))

    def test_a_member_choice_counts_only_while_modern_is_offered(self, app, people):
        member = people['member']
        member.ui = 'modern'
        db.session.commit()
        assert not is_modern(page(client_for(app, member)))
        configure(offer_modern_ui=True)
        assert is_modern(page(client_for(app, member)))

    def test_a_member_can_keep_classic_on_a_modern_domain(self, app, people):
        configure(default_ui='modern')
        people['member'].ui = 'classic'
        db.session.commit()
        assert not is_modern(page(client_for(app, people['member'])))

    def test_a_stored_value_that_is_not_a_ui_is_passed_over(self, app, people):
        configure(offer_modern_ui=True)
        people['member'].ui = 'evil'
        db.session.commit()
        assert not is_modern(page(client_for(app, people['member'])))

    def test_a_domain_manager_may_try_modern_before_it_is_offered(self, app, people):
        admin = people['admin']
        admin.ui = 'modern'
        db.session.commit()
        assert is_modern(page(client_for(app, admin)))
        forget_login()
        with app.test_request_context():
            assert ui.modern_offered() is False

    @pytest.mark.parametrize('value, expected', [('classic', False), ('modern', True), ('nonsense', False),
                                                 ('modern ', False), ('', False)])
    def test_the_session_override_is_checked(self, app, people, value, expected):
        configure(offer_modern_ui=True)
        client = client_for(app)
        client.set_cookie(ui.COOKIE, value, domain=HOST)
        assert is_modern(page(client)) is expected

    def test_a_session_override_of_modern_needs_the_offer(self, app, people):
        client = client_for(app)
        client.set_cookie(ui.COOKIE, 'modern', domain=HOST)
        assert not is_modern(page(client))

    def test_the_override_beats_the_members_choice(self, app, people):
        configure(offer_modern_ui=True)
        people['member'].ui = 'modern'
        db.session.commit()
        client = client_for(app, people['member'])
        client.set_cookie(ui.COOKIE, 'classic', domain=HOST)
        assert not is_modern(page(client))

    def test_it_is_worked_out_once_per_request(self, app, people, monkeypatch):
        calls = []
        real = ui.resolve
        monkeypatch.setattr(ui, 'resolve', lambda: calls.append(1) or real())
        with app.test_request_context():
            assert ui.current_ui() == ui.current_ui() == ui.CLASSIC
        assert calls == [1]

    def test_outside_a_request_it_is_classic(self, app):
        assert ui.current_ui() == ui.CLASSIC and not ui.rendering_modern()

    def test_a_sister_domain_inherits_the_default_domains_default(self, app, admin_domain_branding_domains):
        from app.domain_config import effective
        configure(default_ui='modern', offer_modern_ui=True)
        shop = admin_domain_branding_domains['shop']
        assert ui.domain_default(shop) == ui.MODERN
        with app.test_request_context():
            assert ui.modern_offered(shop)
        shop_row = db.session.get(__import__('app.models', fromlist=['SiteDomain']).SiteDomain, shop.id).config()
        shop_row.default_ui = 'classic'
        db.session.commit()
        clear_domain_cache()
        assert ui.domain_default(shop) == ui.CLASSIC and effective(shop)['offer_modern_ui'] is True

    def test_non_page_responses_never_ask(self, app, people, monkeypatch):
        """Federation, the APIs, feeds and static files never pay for working out the UI: only app.utils.render_template
        asks.
        """
        configure(default_ui='modern')
        asked = []
        monkeypatch.setattr(ui, 'resolve', lambda: asked.append(1) or ui.MODERN)
        client = client_for(app)
        for path in ('/.well-known/nodeinfo', '/nodeinfo/2.0', '/api/v3/site', '/static/js/htmx.min.js',
                     '/tokens/schema/v1.json', '/manifest.json'):
            forget_login()
            client.get(path)
        assert asked == []
        page(client)
        assert asked == [1]


class TestEveryPageIsModern:
    """CMS pages, the error pages and the admin role pages follow the visitor's interface too, because they go through
    app.utils.render_template. The 429 page does not, and an error page falls back to classic when the modern one cannot
    be made.
    """

    def test_a_cms_page_is_in_the_modern_shell_when_modern_is_on(self, app, people):
        from tests.test_cms_page_members_only import a_page
        a_page(url='/subscribe', title='Join us')
        assert not is_modern(page(client_for(app), '/subscribe'))
        configure(default_ui='modern')
        soup = page(client_for(app), '/subscribe')
        assert is_modern(soup) and 'm-compat' not in (soup.find('main', id='m-main').get('class') or [])
        assert soup.find(string=re.compile('be kind'))

    def test_a_members_only_cms_page_still_sends_a_visitor_to_log_in(self, app, people):
        from tests.test_cms_page_members_only import a_page
        configure(default_ui='modern')
        a_page(url='/inside', title='Inside', members_only=True)
        forget_login()
        response = client_for(app).get('/inside')
        assert response.status_code == 302 and '/auth/login' in response.headers['Location']
        assert is_modern(page(client_for(app, people['member']), '/inside'))

    def test_the_not_found_page_is_modern_and_still_a_404(self, app, people):
        configure(default_ui='modern')
        forget_login()
        response = client_for(app).get('/no/such/page')
        assert response.status_code == 404
        assert is_modern(BeautifulSoup(response.get_data(as_text=True), 'html.parser'))

    def test_the_401_and_413_pages_are_modern(self, app, people):
        from werkzeug.exceptions import RequestEntityTooLarge, Unauthorized
        from app.errors.handlers import internal_error_401, request_too_large_413
        configure(default_ui='modern')
        forget_login()
        with app.test_request_context('/somewhere'):
            app.preprocess_request()
            for handler, error, status in ((internal_error_401, Unauthorized(), 401),
                                           (request_too_large_413, RequestEntityTooLarge(), 413)):
                response, code = handler(error)
                assert code == status and 'class="m-ui"' in response.get_data(as_text=True)

    def test_the_429_page_stays_standalone_and_off_the_database(self, app, people, monkeypatch):
        """errors/429.html extends no base on purpose: it answers floods without a database round trip, so it never goes
        through the app's renderer, which reads the viewer and the settings.
        """
        import app.utils as utils
        from werkzeug.exceptions import TooManyRequests
        from app.errors.handlers import rate_limited_429

        def refused(*args, **kwargs):
            raise AssertionError('the 429 page went through app.utils.render_template')
        configure(default_ui='modern')
        forget_login()
        with app.test_request_context('/somewhere'):
            app.preprocess_request()
            monkeypatch.setattr(utils, 'render_template', refused)
            error = TooManyRequests()
            error.retry_after = 30
            response, code = rate_limited_429(error)
            html = response.get_data(as_text=True)
        assert code == 429 and response.headers['Retry-After'] == '30' and 'wait 30 seconds' in html
        assert 'class="m-ui"' not in html

    def test_before_the_request_is_set_up_the_classic_page_answers(self, app, people):
        from app.errors.handlers import page as error_page
        configure(default_ui='modern')
        with app.test_request_context('/somewhere'):   # no preprocess_request: no g.site
            html = error_page('errors/404.html')
        assert 'class="m-ui"' not in html and isinstance(html, str)

    def test_a_failing_modern_render_falls_back_to_the_classic_page(self, app, people, monkeypatch, caplog):
        import app.utils as utils
        from app.errors.handlers import page as error_page

        def broken(*args, **kwargs):
            raise RuntimeError('boom')
        configure(default_ui='modern')
        forget_login()
        with app.test_request_context('/somewhere'):
            app.preprocess_request()
            monkeypatch.setattr(utils, 'render_template', broken)
            html = error_page('errors/413.html')
        assert 'class="m-ui"' not in html and 'fell back to the classic page' in caplog.text

    def test_the_admin_role_pages_are_modern(self, app, people):
        configure(default_ui='modern')
        founder = db.session.get(User, 1)   # roles are for the built-in Admin and user 1 alone
        assert is_modern(page(client_for(app, founder), '/admin/roles'))


class TestRendering:
    """Which template a request renders, and what the compatibility shell wraps round a classic one."""
    def test_a_classic_page_renders_in_the_shell(self, app, people, monkeypatch):
        monkeypatch.setattr(ui, 'has_modern', lambda name: False)   # a page nobody has ported, as a plugin's is
        configure(default_ui='modern')
        soup = page(client_for(app, people['member']))
        main = soup.find('main', id='m-main')
        assert 'm-compat' in main['class']
        assert main.find(id='outer_container').find(string=re.compile('Keyboard shortcuts', re.I))
        assert soup.find('nav', class_='m-rail') and soup.find('nav', class_='m-modes')
        assert not soup.find(id='navbarSupportedContent')
        # modern.css fixes the layer order, so it comes first, before every linked sheet and the compat sheet
        sheets = soup.head.find_all(['style', 'link'])
        sheets = [tag for tag in sheets if tag.name == 'style' or 'stylesheet' in (tag.get('rel') or [])]
        assert sheets[0]['id'] == 'm-modern-css' and '@layer classic, reset' in sheets[0].string
        compat = soup.head.find('style', id='m-classic-compat-css')
        assert sheets.index(compat) == 1 and '@layer components {' in compat.string
        assert re.search(r'@import url\("/static/styles\.css\?changed=[0-9.]+"\) layer\(classic\)', compat.string)
        scripts = [script.get('src', '') for script in soup.find_all('script')]
        assert any('bootstrap' in src for src in scripts) and any('js/scripts.js' in src for src in scripts)

    def test_each_imported_sheet_carries_its_own_version(self, app, people):
        """Static files are cached as immutable: an imported sheet that kept its URL across an upgrade would be served
        stale.
        """
        configure(default_ui='modern')
        css = page(client_for(app)).head.find('style', id='m-modern-css').string
        static = Path(app.static_folder)
        for name in ('reset', 'tokens.default', 'base', 'components', 'utilities', 'viewer'):
            changed = (static / 'css' / 'modern' / f'{name}.css').stat().st_mtime
            assert f'@import url("/static/css/modern/{name}.css?changed={changed}")' in css
        assert css.index('@layer classic,') < css.index('@import')

    def test_versioned_imports_leaves_other_imports_alone(self, app, tmp_path, monkeypatch):
        monkeypatch.setattr(app, 'static_folder', str(tmp_path))
        (tmp_path / 'css').mkdir()
        (tmp_path / 'css' / 'here.css').write_text('a {}')
        (tmp_path / 'top.css').write_text('b {}')
        (tmp_path / 'css' / 'sheet.css').write_text(
            '@import url("here.css") layer(x);\n@import url("../top.css");\n@import url("/static/top.css");\n'
            '@import url("/bootstrap/static/b.css") layer(classic);\n@import url("https://elsewhere.example/e.css");\n'
            '@import url("gone.css");\n.x { color: red; }')
        here = (tmp_path / 'css' / 'here.css').stat().st_mtime
        top = (tmp_path / 'top.css').stat().st_mtime
        with app.test_request_context('/'):
            css = str(ui.versioned_imports('css/sheet.css'))
        assert css == (f'@import url("/static/css/here.css?changed={here}") layer(x);\n'
                       f'@import url("/static/top.css?changed={top}");\n@import url("/static/top.css?changed={top}");\n'
                       '@import url("/bootstrap/static/b.css") layer(classic);\n'
                       '@import url("https://elsewhere.example/e.css");\n'
                       '@import url("/static/css/gone.css");\n.x { color: red; }')

    def test_every_script_carries_the_nonce(self, app, people):
        configure(default_ui='modern')
        client = client_for(app, people['member'])
        forget_login()
        response = client.get('/keyboard_shortcuts')
        soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
        nonce = re.search(r"'nonce-([^']+)'", response.headers['Content-Security-Policy']).group(1)
        executable = [s for s in soup.find_all('script') if s.get('type') not in ('speculationrules',)]
        assert executable and all(s.get('nonce') == nonce for s in executable)

    def test_the_shell_keeps_what_classic_pages_rely_on(self, app, people, monkeypatch):
        monkeypatch.setattr(ui, 'has_modern', lambda name: False)
        configure(default_ui='modern')
        soup = page(client_for(app, people['member']))
        assert soup.find('meta', attrs={'name': 'csrf-token'})['content']
        assert 'x-csrftoken' in soup.body['hx-headers']
        for needed in ('voting_dialog', 'reaction_dialog', 'alt_text_words', 'sr_status', 'loading_animation'):
            assert soup.find(id=needed), needed
        assert soup.find('a', class_='m-skip')['href'] == '#m-main'

    def test_a_ported_page_renders_its_modern_template(self, app, people, monkeypatch):
        configure(default_ui='modern')
        monkeypatch.setattr(ui, 'has_modern', lambda name: name == 'keyboard_shortcuts.html')
        rendered = []
        monkeypatch.setattr(ui.flask, 'render_template', lambda name, **context: rendered.append(name) or 'ported')
        forget_login()
        assert client_for(app).get('/keyboard_shortcuts').get_data(as_text=True) == 'ported'
        assert rendered == ['ui/modern/keyboard_shortcuts.html']

    @pytest.mark.parametrize('headers, expected', [
        ({}, 'ui/modern/keyboard_shortcuts.html'),                                        # a full page
        ({'HX-Request': 'true', 'X-PF-UI': 'modern'}, 'ui/modern/keyboard_shortcuts.html'),  # from a modern page
        ({'HX-Request': 'true'}, 'keyboard_shortcuts.html'),                                # from a shell page
        ({'HX-Request': 'true', 'X-PF-UI': 'classic'}, 'keyboard_shortcuts.html'),
        ({'HX-Request': 'true', 'X-PF-UI': 'MODERN '}, 'keyboard_shortcuts.html'),          # only the exact word
        ({'Sec-Fetch-Dest': 'empty'}, 'keyboard_shortcuts.html'),                          # a shell page's fetch()
        ({'Sec-Fetch-Dest': 'empty', 'X-PF-UI': 'modern'}, 'ui/modern/keyboard_shortcuts.html'),  # a modern script's
        ({'Sec-Fetch-Dest': 'document'}, 'ui/modern/keyboard_shortcuts.html'),             # a navigation
        ({'Sec-Fetch-Dest': 'iframe'}, 'ui/modern/keyboard_shortcuts.html'),
    ])
    def test_a_fragment_follows_the_page_that_asked(self, app, people, monkeypatch, headers, expected):
        """A classic page in the shell must get the classic fragment it can show."""
        configure(default_ui='modern')
        monkeypatch.setattr(ui, 'has_modern', lambda name: name == 'keyboard_shortcuts.html')
        rendered = []
        monkeypatch.setattr(ui.flask, 'render_template', lambda name, **context: rendered.append(name) or 'x')
        forget_login()
        client_for(app).get('/keyboard_shortcuts', headers=headers)
        assert rendered == [expected]

    def test_the_header_never_makes_a_classic_viewer_modern(self, app, people, monkeypatch):
        monkeypatch.setattr(ui, 'has_modern', lambda name: True)
        forget_login()
        response = client_for(app).get('/keyboard_shortcuts', headers={'HX-Request': 'true', 'X-PF-UI': 'modern'})
        html = response.get_data(as_text=True)
        assert 'm-body' not in html and 'navbarSupportedContent' in html
        assert 'X-PF-UI' not in response.vary   # classic fragments never differ by it

    @pytest.mark.parametrize('headers', [{}, {'HX-Request': 'true'}, {'Sec-Fetch-Dest': 'empty'},
                                         {'HX-Request': 'true', 'X-PF-UI': 'modern'}])
    def test_a_modern_answer_varies_on_every_header_that_picks_it(self, app, people, headers):
        """A shared cache must never serve a script's classic fragment as the page, nor the page as a fragment."""
        configure(default_ui='modern')
        forget_login()
        assert set(ui.PAGE_HEADERS) <= set(client_for(app).get('/keyboard_shortcuts', headers=headers).vary)

    def test_the_vary_hook_never_works_out_the_ui_itself(self, app, people, monkeypatch):
        """It runs on error answers too, some with a session that must not be queried (the 429 handler's)."""
        with app.test_request_context('/'):
            monkeypatch.setattr(ui, 'resolve', lambda: pytest.fail('the hook asked the database'))
            response = ui.vary_on_page(__import__('flask').Response('x', mimetype='text/html'))
        assert 'X-PF-UI' not in response.vary

    def test_a_modern_non_html_answer_is_left_alone(self, app, people):
        configure(default_ui='modern')
        forget_login()
        assert 'X-PF-UI' not in client_for(app).get('/tokens/schema/v1.json').vary

    def test_modern_pages_send_the_header_and_the_shell_does_not(self, app, people, monkeypatch):
        configure(default_ui='modern')
        with monkeypatch.context() as unported:
            unported.setattr(ui, 'has_modern', lambda name: False)
            shell = page(client_for(app, people['member']))
        assert '"x-pf-ui"' not in shell.body['hx-headers'] and not shell.find('meta', attrs={'name': 'pf-ui'})
        forget_login()
        soup = BeautifulSoup(client_for(app).get('/ui/styleguide').get_data(as_text=True), 'html.parser')
        headers = soup.body['hx-headers']
        assert soup.find('meta', attrs={'name': 'pf-ui'})['content'] == 'modern'   # for modern scripts' own fetches
        assert '"x-pf-ui": "modern"' in headers and '"x-csrftoken"' in headers
        assert set(json.loads(headers)) == {'x-csrftoken', 'x-pf-ui'}   # still valid JSON

    def test_has_modern_looks_in_the_modern_tree(self):
        assert ui.has_modern('compat_base.html') and not ui.has_modern('errors/500.html')

    def test_modern_names_resolve(self):
        assert ui.modern_name('base.html', 'index.html') == ui.SHELL
        assert ui.modern_name('themes/dillo/base.html', 'index.html') == ui.SHELL
        assert ui.modern_name('_side_pane.html', 'index.html') == '_side_pane.html'
        assert ui.modern_name('base.html', 'ui/modern/compat_base.html') == 'base.html'
        assert ui.modern_name('ui/modern/base.html', 'ui/modern/compat_base.html') == 'ui/modern/base.html'
        assert ui.modern_name('base.html', None) == ui.SHELL

    def test_a_code_themes_override_never_applies(self, app, people, monkeypatch):
        from app import theme_code
        configure(default_ui='modern')
        monkeypatch.setattr(theme_code, 'override_for', lambda name: pytest.fail(f'override asked for {name}'))
        page(client_for(app))

    def test_outside_a_modern_render_names_are_classic(self, app, people):
        """A classic template Flask renders directly (an email, an error page) keeps its own base on a modern domain."""
        from app import theme_code
        configure(default_ui='modern')
        with app.test_request_context():
            assert ui.current_ui() == ui.MODERN and not ui.rendering_modern()
            assert theme_code.join_path('base.html', 'errors/404.html') == 'base.html'

    def test_the_rendering_count_unwinds_after_an_error(self, app, people, monkeypatch):
        configure(default_ui='modern')
        with app.test_request_context():
            monkeypatch.setattr(ui.flask, 'render_template', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('x')))
            with pytest.raises(RuntimeError):
                ui.render_modern('index.html', {})
            assert not ui.rendering_modern()

    def test_the_modern_page_has_no_domain_css_or_theme_script(self, app, people):
        """A domain's own CSS and JS and the classic theme stay with the classic UI."""
        configure(default_ui='modern', additional_css='.domain-own { color: teal }', additional_js='window.domainOwn=1')
        html = page(client_for(app, people['member'])).decode()
        assert 'domain-own' not in html and 'domainOwn' not in html

    def test_a_members_own_css_still_applies(self, app, people):
        configure(default_ui='modern')
        people['member'].additional_css = '.mine { color: purple }'
        db.session.commit()
        assert '.mine { color: purple }' in page(client_for(app, people['member'])).decode()

    def test_the_classic_page_is_untouched_when_modern_is_off(self, app, people):
        html = page(client_for(app, people['member'])).decode()
        assert 'm-rail' not in html and 'css/modern' not in html
        assert 'Try the modern interface' not in html


class TestChrome:
    """The header, the rail, the site menu and the phone's bar."""
    def test_the_mode_pill_marks_the_current_mode(self, app, people):
        configure(default_ui='modern')
        modes = page(client_for(app)).find('nav', class_='m-modes')
        current = modes.find(attrs={'aria-current': 'page'})
        assert current.get_text(strip=True) == 'Community'
        assert modes.find('a', string='Microblog')['href'] == '/timeline'
        assert modes.find('a', string='Tube')['href'] == '/tube'

    @pytest.mark.parametrize('path, mode', [('/c/microblogs', 'microblog'), ('/c/microblogs/x', 'microblog'),
                                            ('/c/microblogsfans', 'community'), ('/', 'community')])
    def test_current_mode(self, app, path, mode):
        with app.test_request_context(path):
            assert ui.current_mode() == mode

    def test_visitors_get_log_in_and_register(self, app, people):
        configure(default_ui='modern')
        rail = page(client_for(app)).find('nav', class_='m-rail')
        assert rail.find('a', href='/auth/login') and not rail.find('a', href='/auth/instance_chooser')   # Join: header
        assert not rail.find('a', href='/notifications')

    def test_a_visitor_sees_join_in_the_header_and_the_ways_in_in_the_site_menu(self, app, people):
        configure(default_ui='modern')
        soup = page(client_for(app))
        join = soup.find(class_='m-tools').find('a', class_='m-join')
        assert join['href'] == '/auth/instance_chooser' and join.get_text(strip=True) == 'Join'
        assert 'm-button' in join['class']
        account = soup.find('details', id='m-site-menu').find('ul', class_='m-site-menu-account')
        assert [(a['href'], a.get_text(strip=True)) for a in account.find_all('a')] == [
            ('/auth/login', 'Log in'), ('/auth/instance_chooser', 'Join')]
        assert not soup.find(class_='m-site-menu-who') and not soup.find('a', href='/auth/logout')

    def test_a_member_logs_out_from_the_site_menu(self, app, people):
        configure(default_ui='modern')
        member = people['member']
        soup = page(client_for(app, member))
        assert not soup.find('a', class_='m-join')
        menu = soup.find('details', id='m-site-menu')
        assert menu.find('p', class_='m-site-menu-who').get_text(strip=True) == f'Signed in as {member.display_name()}'
        account = menu.find('ul', class_='m-site-menu-account')
        assert [(a['href'], a.get_text(strip=True)) for a in account.find_all('a')] == [('/auth/logout', 'Log out')]
        assert not menu.find('a', href='/auth/login')

    def test_members_get_their_navigation_and_an_unread_count(self, app, people):
        configure(default_ui='modern')
        member = people['member']
        member.unread_notifications = 3
        db.session.commit()
        rail = page(client_for(app, member)).find('nav', class_='m-rail')
        badge = rail.find('a', href='/notifications').find(class_='m-badge')
        assert badge.find(attrs={'aria-hidden': 'true'}).get_text() == '3'
        assert badge.find(class_='m-visually-hidden').get_text() == ', 3 unread'
        assert rail.find('a', href='/user/settings') and rail.find('a', href='/bookmarks')
        assert not rail.find('a', href='/admin/')

    def test_an_admin_gets_the_admin_link(self, app, people):
        configure(default_ui='modern')
        rail = page(client_for(app, people['admin'])).find('nav', class_='m-rail')
        assert rail.find('a', href='/admin/')

    def test_every_page_offers_switching_to_classic(self, app, people):
        configure(default_ui='modern')
        form = page(client_for(app)).find('form', class_='m-switch')
        assert form['action'] == '/ui/switch' and form['method'] == 'post'
        assert form.find('input', attrs={'name': 'ui'})['value'] == 'classic'
        assert form.find('input', attrs={'name': 'csrf_token'})['value']

    def test_the_header_searches_and_the_site_menu_switches_too(self, app, people):
        """The phone's tab bar hides the switch, so the site menu carries one too."""
        configure(default_ui='modern')
        soup = page(client_for(app))
        search = soup.find('form', attrs={'role': 'search'})
        assert search['action'] == '/search' and search['method'] == 'get'
        assert soup.find('label', attrs={'for': 'm-search-q'}) and search.find('input', attrs={'name': 'q'})
        switch = soup.find('details', id='m-site-menu').find('form', class_='m-site-menu-switch')
        assert switch['action'] == '/ui/switch' and switch['method'] == 'post'
        assert switch.find('input', attrs={'name': 'ui'})['value'] == 'classic'
        assert switch.find('input', attrs={'name': 'csrf_token'})['value']

    def test_the_footer_links_are_in_a_site_menu_beside_the_mode_pill(self, app, people):
        """The footer's links are in a <details> menu after the mode pill, which works with scripts off."""
        configure(default_ui='modern')
        soup = page(client_for(app))
        assert not soup.find('footer') and not soup.find(class_='m-footer')
        header = soup.find('header', class_='m-header')
        tools = header.find(class_='m-tools')
        assert tools.find_previous_sibling('nav')['class'] == ['m-modes']
        menu = tools.find('details', id='m-site-menu')
        # its own class names: the post and comment action menus' .m-menu rules must not reach it, nor its theirs
        assert menu['class'] == ['m-site-menu'] and not menu.find(class_=re.compile(r'^m-menu'))
        css = (Path(app.static_folder) / 'css' / 'modern' / 'components.css').read_text()
        site_rules = [line for line in css.splitlines() if '.m-site-menu' in line or '.m-tool' in line]
        assert site_rules and not any(re.search(r'\.m-menu\b', line) for line in site_rules)
        summary = menu.find('summary')
        assert summary.find(class_='m-visually-hidden').get_text(strip=True) == 'Site menu'
        assert summary.find('svg')['aria-hidden'] == 'true'
        links = [a['href'] for a in menu.find('nav', attrs={'aria-label': 'Site'}).find_all('a')]
        assert links == ['/about', '/instances', '/modlog', '/privacy', '/keyboard_shortcuts']
        assert menu.find('p', class_='m-site-menu-version').find('a').get_text(strip=True).startswith('PieFed v')

    def test_the_site_menu_has_the_terms_and_the_footer_pages_when_set(self, app, people):
        from tests.test_cms_page_members_only import a_page
        configure(default_ui='modern')
        site = default_config()
        site.tos_url = 'https://example.com/terms'
        db.session.commit()
        a_page(url='/rules', title='Rules', in_footer=True)
        db.session.commit()
        links = [a['href'] for a in page(client_for(app)).find('details', id='m-site-menu').find('nav').find_all('a')]
        assert links[:2] == ['/about', '/rules'] and 'https://example.com/terms' in links

    def test_the_colour_scheme_button_is_drawn_hidden_for_the_script(self, app, people):
        """Light, dark, or as the system: shown by modern_chrome.js, so it is never a dead control."""
        configure(default_ui='modern')
        soup = page(client_for(app))
        button = soup.find(class_='m-tools').find('button', id='m-scheme')
        assert button['type'] == 'button' and button.has_attr('hidden') and button['data-choice'] == 'auto'
        assert [button[f'data-{s}'] for s in ('auto', 'light', 'dark')] == [
            'Color scheme: system', 'Color scheme: light', 'Color scheme: dark']
        assert button.find(class_='m-visually-hidden').get_text(strip=True) == 'Color scheme: system'
        assert [svg['class'][1] for svg in button.find_all('svg')] == ['m-scheme-auto', 'm-scheme-light', 'm-scheme-dark']

    def test_the_rail_collapses_to_icons(self, app, people):
        configure(default_ui='modern')
        rail = page(client_for(app, people['member'])).find('nav', class_='m-rail')
        toggle = rail.find('button', id='m-rail-toggle')
        assert rail['id'] == 'm-rail' and toggle is rail.find(class_='m-nav')
        assert toggle.has_attr('hidden') and toggle['type'] == 'button' and 'm-nav-more' in toggle['class']
        assert toggle['data-collapsed'] == 'false' and toggle.find('span').get_text(strip=True) == 'Collapse menu'
        assert (toggle['data-collapse'], toggle['data-expand']) == ('Collapse menu', 'Expand menu')
        # every link keeps its name as text, which the collapsed rail only hides visually
        for link in rail.find_all('a', class_='m-nav'):
            assert link.find('span').get_text(strip=True)

    def test_the_stored_choices_load_before_paint_and_the_controls_after(self, app, people):
        configure(default_ui='modern')
        soup = page(client_for(app))
        prefs = soup.head.find('script', src=re.compile(r'/static/js/modern_prefs\.js'))
        assert prefs and not prefs.has_attr('type') and not prefs.has_attr('defer') and prefs.has_attr('nonce')
        chrome = soup.body.find('script', src=re.compile(r'/static/js/modern_chrome\.js'))
        assert chrome['type'] == 'module' and chrome.has_attr('nonce')

    def test_the_search_box_keeps_the_query_on_the_results(self, app, people):
        configure(default_ui='modern')
        forget_login()
        soup = BeautifulSoup(client_for(app).get('/search?q=walnut').get_data(as_text=True), 'html.parser')
        assert soup.find('input', id='m-search-q')['value'] == 'walnut'
        assert not page(client_for(app)).find('input', id='m-search-q').has_attr('value')

    def test_the_phone_bar_keeps_five(self, app, people):
        """Home, Search, Write, Alerts and Profile; the rest is marked to hide on a phone."""
        configure(default_ui='modern')
        rail = page(client_for(app, people['member'])).find('nav', class_='m-rail')
        kept = [a['href'] for a in rail.find_all('a', class_='m-nav') if 'm-nav-more' not in a['class']]
        assert kept[0] == '/' and '/search' in kept and '/notifications' in kept and '/add_post' in kept
        assert any(href.startswith('/u/') for href in kept) and len(kept) == 5
        assert 'm-nav-more' in rail.find('form', class_='m-switch')['class']

    def test_flashes_are_announced(self, app, people):
        configure(default_ui='modern')
        client = client_for(app)
        with client.session_transaction() as session:
            session['_flashes'] = [('error', 'Broken'), ('odd', 'Odd category')]
        flashes = page(client).find(class_='m-flashes')
        assert flashes['role'] == 'status'
        assert [p['class'][-1] for p in flashes.find_all('p')] == ['m-notice-error', 'm-notice-info']


class TestViewer:
    """The viewer's own font and text size, in the CSS layer `viewer`. The size comes from a cookie, so only a number in
    range is taken.
    """
    @pytest.mark.parametrize('cookie, expected', [('1.25', 125.0), ('0.5', 50.0), ('3', 300.0), ('0.49', None),
                                                  ('3.01', None), ('nan', None), ('inf', None), ('1}body{', None), ('1e400', None),
                                                  ('', None)])
    def test_the_font_size_cookie_is_only_a_number(self, app, cookie, expected):
        with app.test_request_context(headers={'Cookie': f'fontSize={cookie}'}):
            assert ui.viewer_font_scale() == expected

    def test_no_cookie_and_no_request(self, app):
        assert ui.viewer_font_scale() is None
        with app.test_request_context():
            assert ui.viewer_font_scale() is None

    def test_the_viewer_layer_carries_size_and_font(self, app, people):
        configure(default_ui='modern')
        member = people['member']
        member.font = 'atkinson'
        db.session.commit()
        client = client_for(app, member)
        client.set_cookie('fontSize', '1.5', domain=HOST)
        html = page(client).decode()
        assert '@layer viewer' in html and 'font-size: 150.0%' in html and 'Atkinson' in html

    def test_a_hostile_cookie_never_reaches_the_page(self, app, people):
        configure(default_ui='modern')
        client = client_for(app)
        client.set_cookie('fontSize', '1}</style><script>alert(1)</script>', domain=HOST)
        html = page(client).decode()
        assert 'alert(1)' not in html and '@layer viewer' not in html


class TestSwitch:
    """`/ui/switch`: a visitor's choice lasts the browser session, a member's is saved."""
    def post(self, app, client, value, token=None):
        """Post the choice; a token of the client's own unless `token` is given."""
        forget_login()
        return client.post('/ui/switch', data={'ui': value, 'csrf_token': token if token is not None else csrf(app, client)},
                           headers={'Referer': 'http://localhost/keyboard_shortcuts'})

    def test_a_visitor_switches_for_the_session(self, app, people):
        configure(default_ui='modern')
        client = client_for(app)
        response = self.post(app, client, 'classic')
        assert response.status_code == 302
        cookie = next(h for h in response.headers.getlist('Set-Cookie') if h.startswith('ui='))
        assert cookie.startswith('ui=classic;') and 'HttpOnly' in cookie and 'SameSite=Lax' in cookie
        assert 'Expires' not in cookie   # the browser session only
        assert not is_modern(page(client))

    def test_a_member_switch_is_saved(self, app, people):
        configure(offer_modern_ui=True)
        member = people['member']
        client = client_for(app, member)
        assert self.post(app, client, 'modern').status_code == 302
        assert db.session.get(User, member.id).ui == 'modern'
        assert is_modern(page(client))

    def test_modern_is_refused_where_it_is_not_offered(self, app, people):
        client = client_for(app, people['member'])
        assert self.post(app, client, 'modern').status_code == 400
        assert db.session.get(User, people['member'].id).ui == ''

    @pytest.mark.parametrize('value', ['', 'Modern', 'modern ', 'x' * 500, '<script>'])
    def test_anything_else_is_refused(self, app, people, value):
        configure(offer_modern_ui=True)
        assert self.post(app, client_for(app), value).status_code == 400

    def test_a_bad_csrf_token_is_refused(self, app, people):
        client = client_for(app)
        assert self.post(app, client, 'classic', token='forged').status_code == 400

    def test_get_is_not_allowed(self, app, people):
        assert client_for(app).get('/ui/switch').status_code == 405

    def test_a_refused_switch_sets_nothing(self, app, people):
        response = self.post(app, client_for(app), 'modern')
        assert response.status_code == 400
        assert not [h for h in response.headers.getlist('Set-Cookie') if h.startswith('ui=')]

    def test_it_never_redirects_off_site(self, app, people):
        client = client_for(app)
        forget_login()
        response = client.post('/ui/switch', data={'ui': 'classic', 'csrf_token': csrf(app, client)},
                               headers={'Referer': 'https://evil.example/'})
        assert response.headers['Location'] in ('/', 'http://localhost/')

    def test_classic_offers_the_modern_ui_only_where_it_is_offered(self, app, people):
        member = people['member']
        assert 'Try the modern interface' not in page(client_for(app, member)).decode()
        configure(offer_modern_ui=True)
        form = page(client_for(app, member)).find('button', string='Try the modern interface').find_parent('form')
        assert form['action'] == '/ui/switch' and form.find('input', attrs={'name': 'ui'})['value'] == 'modern'


class TestUserSettings:
    """The choice of interface on a member's settings page."""
    @pytest.fixture(autouse=True)
    def csrf_on(self, app, monkeypatch):
        """The settings form needs its token to render."""
        monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the page renders form.csrf_token

    def test_the_choice_is_shown_only_where_modern_is_offered(self, app, people):
        client = client_for(app, people['member'])
        assert not page(client, '/user/settings').find('select', attrs={'name': 'ui'})
        configure(offer_modern_ui=True)
        select = page(client, '/user/settings').find('select', attrs={'name': 'ui'})
        assert [option['value'] for option in select.find_all('option')] == ['', 'classic', 'modern']
        assert select.find_parent('section')['id'] == 'appearance'

    def settings_form(self, app, client):
        """The page's form as a browser would send it unchanged."""
        soup = page(client, '/user/settings')
        form = soup.find('select', attrs={'name': 'theme'}).find_parent('form')
        data = {}
        for field in form.find_all(['input', 'select', 'textarea']):
            name = field.get('name')
            if not name or field.get('type') == 'submit':
                continue
            if field.name == 'select':
                chosen = field.find('option', selected=True) or field.find('option')
                if field.has_attr('multiple'):
                    continue
                data[name] = chosen['value'] if chosen else ''
            elif field.get('type') == 'checkbox':
                if field.has_attr('checked'):
                    data[name] = field.get('value', 'y')
            elif field.name == 'textarea':
                data[name] = field.get_text()
            else:
                data[name] = field.get('value', '')
        assert data['csrf_token']   # the page's own token, as a browser would post it
        return data

    @pytest.mark.parametrize('posted, offered, stored', [('modern', True, 'modern'), ('classic', False, 'classic'),
                                                          ('', True, ''), ('modern', False, 'start'),
                                                          ('nonsense', True, 'start')])
    def test_saving_the_choice(self, app, people, posted, offered, stored):
        member = people['member']
        member.ui = 'start'   # a marker: what an unchanged choice leaves
        db.session.commit()
        if offered:
            configure(offer_modern_ui=True)
        client = client_for(app, member)
        client.set_cookie(ui.COOKIE, 'classic', domain=HOST)
        data = self.settings_form(app, client)
        data['ui'] = posted
        forget_login()
        response = client.post('/user/settings', data=data)
        assert response.status_code == 302, response.get_data(as_text=True)[:500]
        assert db.session.get(User, member.id).ui == stored
        cleared = any(header.startswith('ui=;') for header in response.headers.getlist('Set-Cookie'))
        assert cleared is (stored != 'start')


class TestDomainSettings:
    """The modern UI's fields on the admin's site page: the default domain always holds a value, another domain may
    inherit.
    """
    def test_the_fields_save_on_the_default_domain(self, app, admin_domain_branding_domains, admin_domain_branding_admin):
        from tests.test_admin_domain_branding import save
        first = admin_domain_branding_domains['first']
        response = save(admin_domain_branding_admin, first, default_ui='modern', offer_modern_ui='yes', contact_email=CONTACT)
        assert response.status_code == 302
        row = default_config()
        db.session.refresh(row)
        assert (row.default_ui, row.offer_modern_ui) == ('modern', True)

    def test_a_sister_may_inherit_or_set_its_own(self, app, admin_domain_branding_domains, admin_domain_branding_admin):
        from app.domain_config import own_config
        from tests.test_admin_domain_branding import save
        shop = admin_domain_branding_domains['shop']
        save(admin_domain_branding_admin, shop, default_ui='modern', offer_modern_ui='no')
        db.session.expire_all()
        assert (own_config(shop.id).default_ui, own_config(shop.id).offer_modern_ui) == ('modern', False)
        save(admin_domain_branding_admin, shop, default_ui='', offer_modern_ui='')
        db.session.expire_all()
        assert (own_config(shop.id).default_ui, own_config(shop.id).offer_modern_ui) == (None, None)

    @pytest.mark.parametrize('posted', [{'default_ui': 'fancy', 'offer_modern_ui': 'maybe'}, {}])
    def test_a_value_not_on_offer_keeps_what_is_stored(self, app, admin_domain_branding_domains,
                                                       admin_domain_branding_admin, posted):
        from tests.test_admin_domain_branding import save
        first = admin_domain_branding_domains['first']
        configure(default_ui='modern', offer_modern_ui=True)
        save(admin_domain_branding_admin, first, contact_email=CONTACT, **posted)
        row = default_config()
        db.session.refresh(row)
        assert (row.default_ui, row.offer_modern_ui) == ('modern', True)

    def test_the_default_domain_never_stores_a_blank(self, app, admin_domain_branding_domains,
                                                   admin_domain_branding_admin):
        from tests.test_admin_domain_branding import save
        first = admin_domain_branding_domains['first']
        save(admin_domain_branding_admin, first, default_ui='', offer_modern_ui='', contact_email=CONTACT)   # '' is not offered there
        row = default_config()
        db.session.refresh(row)
        assert (row.default_ui, row.offer_modern_ui) == ('classic', False)

    def test_the_page_shows_the_stored_values(self, app, admin_domain_branding_domains, admin_domain_branding_admin):
        client, _token = admin_domain_branding_admin
        configure(default_ui='modern', offer_modern_ui=True)
        first = admin_domain_branding_domains['first']
        forget_login()
        soup = BeautifulSoup(client.get(f'/admin/site?domain={first.id}').get_data(as_text=True), 'html.parser')
        assert soup.find('select', attrs={'name': 'default_ui'}).find('option', selected=True)['value'] == 'modern'
        assert soup.find('select', attrs={'name': 'offer_modern_ui'}).find('option', selected=True)['value'] == 'yes'

    def test_a_sisters_page_offers_inheriting(self, app, admin_domain_branding_domains, admin_domain_branding_admin):
        client, _token = admin_domain_branding_admin
        shop = admin_domain_branding_domains['shop']
        forget_login()
        soup = BeautifulSoup(client.get(f'/admin/site?domain={shop.id}').get_data(as_text=True), 'html.parser')
        options = [o['value'] for o in soup.find('select', attrs={'name': 'offer_modern_ui'}).find_all('option')]
        assert options == ['', 'no', 'yes']

    def test_the_choices(self):
        from app.admin.routes import UI_SETTINGS, ui_setting_choices
        with __import__('flask').current_app.test_request_context():
            first, sister = ui_setting_choices(True), ui_setting_choices(False)
        assert set(first) == set(sister) == set(UI_SETTINGS)
        assert {field: [v for v, _ in options] for field, options in first.items()} == {
            'default_ui': ['classic', 'modern'], 'offer_modern_ui': ['no', 'yes'], 'show_scores': ['always', 'after_vote']}
        assert all(options[0][0] == '' for options in sister.values())

    def test_scores_save_and_show(self, app, admin_domain_branding_domains, admin_domain_branding_admin):
        """The default domain always has a value; another domain inherits until it sets one."""
        from app.domain_config import own_config
        from tests.test_admin_domain_branding import save
        first, shop = admin_domain_branding_domains['first'], admin_domain_branding_domains['shop']
        assert save(admin_domain_branding_admin, first, show_scores='after_vote', contact_email=CONTACT).status_code == 302
        row = default_config()
        db.session.refresh(row)
        assert row.show_scores == 'after_vote'
        client, _token = admin_domain_branding_admin
        forget_login()
        soup = BeautifulSoup(client.get(f'/admin/site?domain={first.id}').get_data(as_text=True), 'html.parser')
        assert soup.find('select', attrs={'name': 'show_scores'}).find('option', selected=True)['value'] == 'after_vote'
        save(admin_domain_branding_admin, shop, show_scores='always')
        db.session.expire_all()
        assert own_config(shop.id).show_scores == 'always'
        save(admin_domain_branding_admin, shop, show_scores='')
        db.session.expire_all()
        assert own_config(shop.id).show_scores is None
        save(admin_domain_branding_admin, first, show_scores='', contact_email=CONTACT)
        db.session.refresh(row)
        assert row.show_scores == 'after_vote'

    def test_the_default_domain_falls_back_when_nothing_is_stored(self, app, admin_domain_branding_domains,
                                                                 admin_domain_branding_admin):
        from tests.test_admin_domain_branding import save
        configure(show_scores=None)
        save(admin_domain_branding_admin, admin_domain_branding_domains['first'], contact_email=CONTACT)
        row = default_config()
        db.session.refresh(row)
        assert row.show_scores == 'always'


class TestScores:
    """`ui.score_visible`: when a viewer is shown an item's score."""
    @pytest.fixture
    def item(self, people):
        """A post by the domain admin, in a community nobody moderates."""
        from types import SimpleNamespace
        return SimpleNamespace(user_id=people['admin'].id, community_id=4242)

    def visible(self, app, user, item, voted=False):
        """Whether `user` (None for a visitor) sees the item's score."""
        with app.test_request_context():
            if user is not None:
                __import__('flask_login').login_user(user)
            return ui.score_visible(item, voted)

    @pytest.mark.parametrize('value, expected', [(None, 'always'), ('always', 'always'), ('after_vote', 'after_vote'),
                                                 ('nonsense', 'always')])
    def test_the_setting(self, app, people, value, expected):
        configure(show_scores=value)
        with app.test_request_context():
            assert ui.scores_setting() == expected

    def test_always_shows_to_everyone(self, app, people, item):
        assert self.visible(app, None, item) and self.visible(app, people['member'], item)

    def test_after_vote_hides_until_the_viewer_votes(self, app, people, item):
        configure(show_scores='after_vote')
        assert not self.visible(app, None, item)
        assert not self.visible(app, people['member'], item)
        assert self.visible(app, people['member'], item, voted=True)

    def test_the_author_and_moderators_always_see_it(self, app, people, item, monkeypatch):
        configure(show_scores='after_vote')
        assert self.visible(app, people['admin'], item)
        monkeypatch.setattr(ui.utils, 'moderating_communities_ids', lambda user_id: [4242])
        assert self.visible(app, people['member'], item)


class TestStyleguide:
    """The page that shows every component, for whoever builds with them."""
    def test_it_is_not_found_where_modern_is_not_offered(self, app, people):
        assert client_for(app).get('/ui/styleguide').status_code == 404

    def test_it_shows_every_component_and_the_contrast_table(self, app, people):
        from app.tokens.schema import PAIRS, ROLES
        configure(offer_modern_ui=True)
        soup = page(client_for(app), '/ui/styleguide')
        assert is_modern(soup)
        for component in ('m-button', 'm-modes', 'm-tabs', 'm-card', 'm-chip', 'm-input', 'm-notice', 'm-pager'):
            assert soup.find(class_=component), component
        assert len(soup.find_all('li', class_='m-swatch')) == len(ROLES)
        assert len(soup.find('table').find('tbody').find_all('tr')) == len(PAIRS)


def test_every_direct_flask_renderer_is_listed():
    pattern = re.compile(r'flask\.render_template\b|from flask import[^\n]*\brender_template\b')
    found = {str(path.relative_to(REPO)) for path in (REPO / 'app').rglob('*.py') if pattern.search(path.read_text())}
    assert found == set(ui.DIRECT_RENDERERS)


def test_ui_choices_and_globals(app):
    with app.test_request_context():
        assert [value for value, _label in ui.ui_choices()] == ['', 'classic', 'modern']
    for name in ('ui', 'ui_mode', 'viewer_font_scale', 'token_stylesheets', 'microblogs_name', 'modern_offered'):
        assert name in app.jinja_env.globals


def test_set_choice_and_forget_choice(app, people):
    from flask import Response
    with app.test_request_context():
        response = Response()
        assert ui.set_choice('modern', response) is False and not response.headers.getlist('Set-Cookie')
        assert ui.set_choice('classic', response) is True
        ui.forget_choice(response)   # no cookie came with this request: nothing to delete
        assert len(response.headers.getlist('Set-Cookie')) == 1
    with app.test_request_context(headers={'Cookie': 'ui=classic'}):
        response = Response()
        ui.forget_choice(response)
        assert response.headers.getlist('Set-Cookie')[0].startswith('ui=;')
    ui.forget_choice(Response())   # outside a request


class TestPageLanguage:
    """<html lang> on classic and modern pages: the language the member chose, else the one the page is shown in."""

    @pytest.mark.parametrize('choice', ['classic', 'modern'])
    def test_a_member_without_a_language_gets_the_page_locale(self, app, people, choice):
        people['member'].interface_language = None
        db.session.commit()
        configure(offer_modern_ui=True)
        client = client_for(app, people['member'])
        client.set_cookie(ui.COOKIE, choice, domain=HOST)
        soup = page(client)
        assert is_modern(soup) is (choice == 'modern')
        assert soup.html['lang'] == 'en'

    @pytest.mark.parametrize('choice', ['classic', 'modern'])
    def test_a_member_with_a_language_gets_it(self, app, people, choice):
        people['member'].interface_language = 'fr'
        db.session.commit()
        configure(offer_modern_ui=True)
        client = client_for(app, people['member'])
        client.set_cookie(ui.COOKIE, choice, domain=HOST)
        assert page(client).html['lang'] == 'fr'

    @pytest.mark.parametrize('choice', ['classic', 'modern'])
    def test_a_visitor_gets_the_language_the_page_is_in(self, app, people, choice):
        configure(offer_modern_ui=True)
        client = client_for(app)
        client.set_cookie(ui.COOKIE, choice, domain=HOST)
        forget_login()
        response = client.get('/keyboard_shortcuts', headers={'Accept-Language': 'de'})
        assert BeautifulSoup(response.get_data(as_text=True), 'html.parser').html['lang'] == 'de'

    def test_outside_a_request_or_before_the_locale_is_set(self, app):
        with app.app_context():
            assert ui.page_language() == 'en'
        with app.test_request_context():
            assert ui.page_language() == 'en'
        assert 'page_language' in app.jinja_env.globals
