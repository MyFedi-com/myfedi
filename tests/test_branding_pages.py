"""Each domain's pages show its own branding (project 4, Task 2).

Pages read the Jinja value `branding`, the current domain's effective `Branding` (app/branding.py), never `g.site`'s
branding fields. The default domain's branding is `Site` row 1, so its pages do not change by a byte: the golden copies in
tests/golden/branding/ were captured from the code before this task (BASE 74e2e82f6), for one fixed fixture. Only what
varies per request or per checkout is masked (`stable`): the script nonce, a static file's mtime and the release.

A missing golden file is written from the served page and the test fails, so a capture is always deliberate: delete
the file, run once, review the diff and commit it."""
import re
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from cachelib import SimpleCache
from flask import g, session as flask_session
from flask_wtf.csrf import generate_csrf
from jinja2 import ChoiceLoader, DictLoader

from app import cache, db
from app.models import CmsPage, DomainConfig, Instance, Language, Site
from app.storefront import clear_domain_cache
from app.utils import current_theme
from tests.conftest import forget_login
from tests.factories import grant_permission
from tests.two_domains import FIRST, ONION, onion_request
from tests.factories import configure

pytestmark = pytest.mark.usefixtures('site')

GOLDEN = Path(__file__).parent / 'golden' / 'branding'
TEMPLATES = Path(__file__).parent.parent / 'app' / 'templates'
PROXY = '10.89.0.2'
DEFAULT_BASE = f'https://{FIRST}'
ONION_HEADERS = {'X-PieFed-Via': 'onion', 'X-Forwarded-For': '10.89.0.7'}
CREATED = datetime(2025, 3, 4, 5, 6, 7)

SITE_VALUES = dict(name='Golden Site', description='The golden tagline', logo='/static/media/golden_100.png',
                   logo_180='/static/media/golden_180.png', logo_152='/static/media/golden_152.png',
                   logo_32='/static/media/golden_32.png', logo_16='/static/media/golden_16.png',
                   default_theme='pyroclast', additional_css='.golden-site { color: gold; }',
                   sidebar_html='<p>The golden sidebar</p>', about_html='<p>The golden about</p>')
ONION_VALUES = dict(name='Onion Branded', description='The onion tagline', logo='/static/media/onion_logo.svg',
                    logo_180='/static/media/onion_180.png', logo_152='/static/media/onion_152.png',
                    logo_32='/static/media/onion_32.png', logo_16='/static/media/onion_16.png',
                    default_theme='forest', additional_css='.onion-own { color: purple; }',
                    sidebar='The onion sidebar', sidebar_html='<p>The onion sidebar</p>',
                    about_html='<p>The onion about</p>')

PAGES = {'index.html': '/', 'about.html': '/about', 'community.html': '/c/goldart',
         'keyboard_shortcuts.html': '/keyboard_shortcuts'}


def onion_branding(two_domains, **values):
    configure(two_domains.domains[1], **values)
    db.session.commit()
    clear_domain_cache()


def log_in(client, user, base_url=None):
    with client.session_transaction(base_url=base_url) as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def visit(app, path, onion=False, user=None, client=None):
    forget_login()   # each visit is its own caller
    client = client or app.test_client()
    if not onion:
        if user is not None:
            log_in(client, user, DEFAULT_BASE)
        return client.get(path, base_url=DEFAULT_BASE)
    if user is not None:
        log_in(client, user, f'http://{ONION}')
    response = None
    for _ in range(3):   # a cookieless onion request is sent out and back for its session cookie (app/onion_guard.py)
        response = client.get(path, base_url=f'http://{ONION}', headers=ONION_HEADERS,
                              environ_base={'REMOTE_ADDR': PROXY})
        if response.status_code != 303:
            break
        path = response.headers['Location']
    return response


def page(app, path, **kwargs) -> str:
    response = visit(app, path, **kwargs)
    assert response.status_code == 200, (path, response.headers.get("Location"))
    return response.get_data(as_text=True)


def stable(app, body: str) -> str:
    """The page with what varies per request or per checkout masked: the nonce, the CSRF token, mtimes and the
    release."""
    token = re.search(r'<meta name="csrf-token" content="([^"]*)">', body)
    if token:
        body = body.replace(token.group(1), '{CSRF}')
    body = re.sub(r'nonce="[^"]*"', 'nonce="{NONCE}"', body)
    body = re.sub(r'nonce-[^\']*\'', "nonce-{NONCE}'", body)
    body = re.sub(r'changed=[0-9.]+', 'changed={MTIME}', body)
    return body.replace(app.config['VERSION'], '{VERSION}')


@pytest.fixture
def clock_before_utc_midnight(monkeypatch):
    """A new row's `created_at` default reads 23:59:59 UTC on the last day of 2026, so the date a row is created on
    differs from the one the golden was captured on."""
    default = Instance.__table__.c.created_at.default
    monkeypatch.setattr(default, 'arg', lambda ctx: datetime(2026, 12, 31, 23, 59, 59))


def test_about_golden_does_not_depend_on_the_creation_date(app, clock_before_utc_midnight, branded):
    body = stable(app, page(app, '/about'))
    assert body == (GOLDEN / 'about.html').read_text()


@pytest.mark.parametrize('name, path', sorted(PAGES.items()))
def test_default_domain_pages_unchanged(app, branded, name, path):
    onion_branding(branded, **ONION_VALUES)   # the onion's own branding changes nothing on the default domain
    body = stable(app, page(app, path))
    golden = GOLDEN / name
    if not golden.exists():
        golden.parent.mkdir(parents=True, exist_ok=True)
        golden.write_text(body)
        pytest.fail(f'captured {golden}; review it and run again')
    assert body == golden.read_text()


def test_onion_header_title_logo_sidebar_about_css_are_its_own(app, branded):
    onion_branding(branded, **ONION_VALUES)
    home = page(app, '/', onion=True)
    assert '<title>Onion Branded - The onion tagline</title>' in home
    assert '/static/media/onion_logo.svg' in home            # the header logo, an SVG, and og:image
    assert 'Onion Branded</a>' in home                       # the header's name
    for icon in ('onion_180.png', 'onion_152.png', 'onion_32.png', 'onion_16.png'):
        assert f'/static/media/{icon}' in home
    assert '.onion-own { color: purple; }' in home
    assert '<p>The onion sidebar</p>' in home
    assert '<meta name="description" content="The onion about" />' in home   # from its own About text
    assert 'About Onion Branded' in home
    assert '<strong>The onion tagline</strong>' in home
    about = page(app, '/about', onion=True)
    assert 'About Onion Branded' in about
    assert '<p>The onion about</p>' in about
    for site_value in ('Golden Site', 'golden tagline', 'golden_', '<p>The golden sidebar</p>', 'golden about',
                       '.golden-site'):
        assert site_value not in home + about


def test_onion_without_own_branding_shows_the_default_domains(app, branded):
    home = page(app, '/', onion=True)
    assert '<title>Golden Site - The golden tagline</title>' in home
    assert '<p>The golden sidebar</p>' in home
    assert '.golden-site { color: gold; }' in home


def test_user_theme_beats_domain_theme(app, branded):
    onion_branding(branded, default_theme='forest')
    fan = branded.local_user('themefan', branded.domains[1])
    fan.theme = 'amethyst'
    db.session.commit()
    home = page(app, '/', onion=True, user=fan)
    assert 'themes/amethyst/styles.css' in home
    assert 'themes/forest/styles.css' not in home


def test_domain_theme_beats_site_theme_for_visitors(app, branded):
    onion_branding(branded, default_theme='forest')
    onion_home = page(app, '/', onion=True)
    assert 'themes/forest/styles.css' in onion_home
    assert 'themes/pyroclast/styles.css' not in onion_home
    assert 'themes/pyroclast/styles.css' in page(app, '/')


def test_a_domain_can_choose_the_piefed_theme(app, branded):
    """PieFed is the first theme the branding form offers. It has no theme directory, so it is never 'shipped', but a
    domain that picks it renders in it, over a site default of pyroclast."""
    onion_branding(branded, default_theme='piefed')
    with onion_request(app):
        g.site = db.session.get(Site, 1)
        assert current_theme() == 'piefed'
    onion_home = page(app, '/', onion=True)
    assert re.search(r'/static/themes/[^/"]+/styles\.css\?changed', onion_home) is None
    assert 'themes/pyroclast/styles.css' in page(app, '/')   # the default domain keeps the site default


def test_unknown_stored_theme_falls_back(app, branded):
    """Review Focus 3: a domain's stored theme no longer shipped renders with the next one in theme order, no 500."""
    onion_branding(branded, default_theme='gone-theme')
    home = page(app, '/', onion=True)
    assert 'gone-theme' not in home
    assert 'themes/pyroclast/styles.css' in home
    site = db.session.get(Site, 1)
    site.default_theme = 'also-gone'
    db.session.commit()
    clear_domain_cache()
    with onion_request(app):
        g.site = db.session.get(Site, 1)   # as before_request sets it
        assert current_theme() == 'piefed'
    for onion in (True, False):
        home = page(app, '/', onion=onion)
        assert 'also-gone' not in home
        assert 'gone-theme' not in home
        # piefed, the last in theme order, has no stylesheet of its own
        assert re.search(r'/static/themes/[^/"]+/styles\.css\?changed', home) is None


def test_no_template_reads_site_branding_directly():
    """A ratchet: pages and emails read `branding` (or `current_branding()` in a macro file), the domain's, never
    `g.site`'s or the bare `site` value's branding fields. An email renders under the recipient's home domain (Task 3),
    so its `branding` is that domain's."""
    fields = 'name|description|logo|logo_180|logo_152|logo_32|logo_16|default_theme|additional_css|sidebar|' \
             'sidebar_html|about|about_html'
    pattern = re.compile(rf'(?<![\w.])(g\.)?site\.({fields})\b')   # g.site and the bare `site` context value
    hits = [f'{path.relative_to(TEMPLATES)}:{number}: {line.strip()}'
            for path in sorted(TEMPLATES.rglob('*')) if path.is_file()
            for number, line in enumerate(path.read_text(errors='replace').splitlines(), 1) if pattern.search(line)]
    assert hits == []


def test_a_macro_imported_without_context_reads_the_domains_branding(app, branded):
    """An imported macro file sees only Jinja globals, not context-processor values: `current_branding` is one."""
    onion_branding(branded, name='Onion Branded')
    env = app.jinja_env.overlay(loader=ChoiceLoader([DictLoader({
        'macro.html': '{% macro shop_name() %}{{ current_branding().name }}{% endmacro %}'}), app.jinja_env.loader]))
    with onion_request(app):
        assert env.from_string("{% from 'macro.html' import shop_name %}{{ shop_name() }}").render() == 'Onion Branded'
    macros = [TEMPLATES / 'post' / 'post_teaser' / '_macros.html',
              TEMPLATES / 'themes' / 'dillo' / 'post' / 'post_teaser' / '_macros.html']
    for path in macros:
        assert re.search(r'(?<![\w.])branding\.', path.read_text()) is None, path


# ---------------------------------------------------------------------------------------------------------------------
# A site-settings save shows on the next page load: the default domain's branding is memoised (app/branding.py), so each
# save of a Site branding field clears it.

@pytest.fixture
def real_cache(app, monkeypatch):
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    clear_domain_cache()


@pytest.fixture
def settings_admin(app, branded):
    admin = branded.local_user('settingsadmin', branded.domains[0])
    grant_permission(admin, 'change instance settings')
    db.session.add(Language(id=2, code='en', name='English'))
    db.session.commit()
    client = app.test_client()
    log_in(client, admin)
    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return client, token


def test_site_profile_save_shows_on_next_page_load(app, branded, real_cache, settings_admin):
    client, token = settings_admin
    assert 'Golden Site' in page(app, '/about')   # memoised now
    forget_login()
    with patch('app.admin.routes.render_template', return_value='rendered'):
        response = client.post('/admin/site', content_type='multipart/form-data',
                               data={'name': 'Renamed Site', 'description': 'A new tagline', 'about': 'New about',
                                     'sidebar': 'New sidebar', 'legal_information': '', 'tos_url': '',
                                     'announcement': '', 'contact_email': 'admin@example.com', 'submit': 'Save',
                                     'csrf_token': token, 'logo': (b'', '')})
    assert response.status_code == 302 and '/admin/site?domain=' in response.headers['Location']
    about = page(app, '/about')
    assert 'About Renamed Site' in about
    assert 'New about' in about
    assert 'Golden Site' not in about


def test_the_default_domains_look_saved_shows_on_next_page_load(app, branded, real_cache, settings_admin):
    """The default domain's theme and CSS are on the Site page (MT4), and its save clears the memo too."""
    client, token = settings_admin
    assert '.golden-site' in page(app, '/')   # memoised now
    forget_login()
    with patch('app.admin.routes.render_template', return_value='rendered'):
        response = client.post('/admin/site', content_type='multipart/form-data', data={
            'name': 'Golden Site', 'contact_email': 'admin@example.com', 'default_theme': 'forest',
            'additional_css': '.renamed { color: red; }', 'submit': 'Save', 'csrf_token': token, 'logo': (b'', '')})
    assert response.status_code == 302 and '/admin/site?domain=' in response.headers['Location']
    home = page(app, '/')
    assert '.renamed { color: red; }' in home
    assert '.golden-site' not in home
    assert 'themes/forest/styles.css' in home


def json_ld(body: str) -> dict:
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', body, re.S)
    assert len(blocks) == 1
    return __import__('json').loads(blocks[0])


@pytest.mark.parametrize('path', ['/', '/about'])
def test_the_home_and_about_pages_name_the_site_for_search_engines(app, branded, path):
    onion_branding(branded, **ONION_VALUES)
    organization, website = json_ld(page(app, path))['@graph']
    assert organization == {'@type': 'Organization', '@id': f'{DEFAULT_BASE}/#organization', 'name': 'Golden Site',
                            'url': f'{DEFAULT_BASE}/', 'logo': f'{DEFAULT_BASE}/static/media/golden_100.png'}
    assert website == {'@type': 'WebSite', '@id': f'{DEFAULT_BASE}/#website', 'name': 'Golden Site',
                       'url': f'{DEFAULT_BASE}/', 'description': 'The golden tagline',
                       'publisher': {'@id': f'{DEFAULT_BASE}/#organization'}}
    onion_organization, onion_website = json_ld(page(app, path, onion=True))['@graph']   # each domain names itself
    assert onion_organization['name'] == onion_website['name'] == 'Onion Branded'
    assert onion_organization['url'] == f'http://{ONION}/'
    assert onion_organization['logo'] == f'http://{ONION}/static/media/onion_logo.svg'


def default_branding(**values):
    site = db.session.get(Site, 1)
    for name, value in values.items():
        setattr(site, name, value)
    db.session.commit()
    clear_domain_cache()


def test_the_site_data_leaves_out_what_the_branding_does_not_state(app, branded):
    default_branding(logo='https://cdn.example/logo.png', description='')
    organization, website = json_ld(page(app, '/'))['@graph']
    assert organization['logo'] == 'https://cdn.example/logo.png'   # already absolute: kept as it is
    assert 'description' not in website


def test_the_site_data_has_no_logo_when_none_is_set(app, branded):
    default_branding(logo='')
    organization, _ = json_ld(page(app, '/'))['@graph']
    assert 'logo' not in organization


def test_a_page_with_no_site_data_has_no_block(app, branded):
    assert 'application/ld+json' not in page(app, '/keyboard_shortcuts')


def test_without_about_text_the_descriptions_fall_back(app, branded):
    default_branding(about_html='', about='', sidebar='The golden sidebar')
    assert '<meta name="description" content="The golden sidebar" />' in page(app, '/')
    assert '<meta name="description" content="The golden tagline" />' in page(app, '/about')


def test_the_about_text_describes_the_about_page(app, branded):
    onion_branding(branded, **ONION_VALUES)
    assert '<meta name="description" content="The onion about" />' in page(app, '/about', onion=True)


@pytest.mark.parametrize('html, text', [
    ('<p>One thought.\nStill it.</p>\n<h2>Next</h2>\n<p>Another.</p>', 'One thought. Still it.'),
    ('<h2>A heading first</h2><p>Then the paragraph.</p>', 'Then the paragraph.'),
    ('<ul><li>no</li><li>paragraph</li></ul>', 'noparagraph'),
    ('', ''),
    (None, ''),
])
def test_a_description_is_the_first_paragraph(html, text):
    from app.main.routes import first_paragraph_text
    assert first_paragraph_text(html) == text


def test_a_long_about_text_describes_the_pages_with_its_first_paragraph_only(app, branded):
    default_branding(about_html='<p>The golden opening sentence.</p>\n<h2>What you get</h2>\n<ul><li>More</li></ul>')
    for path in ('/', '/about'):
        assert '<meta name="description" content="The golden opening sentence." />' in page(app, path)


def test_an_about_cms_page_describes_it_with_its_first_paragraph(app, branded):
    db.session.add(CmsPage(url='/about', title='About', body='x',
                           body_html='<h2>Who we are</h2><p>The page\nopening.</p><p>The rest.</p>'))
    db.session.commit()
    assert '<meta name="description" content="The page opening." />' in page(app, '/about')


def test_the_onion_names_its_own_site_pages(app, branded):
    """A sister domain's copy of the site's own pages names the default domain's as canonical (owner ruling
    2026-12-20), but an onion page names only onion URLs, its canonical too, and its sitemap still lists them."""
    about = page(app, '/about', onion=True)
    assert re.search(rf'<link rel="canonical" href="http://{re.escape(ONION)}/about"', about)
    from app import cache
    cache.clear()
    sitemap = visit(app, '/sitemap.xml', onion=True).get_data(as_text=True)
    assert f'http://{ONION}/about</loc>' in sitemap
