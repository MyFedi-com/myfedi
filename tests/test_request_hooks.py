"""app/request_hooks.py: before_request, after_request, the context processor, the Jinja globals and filters, the
teardown and the shell context, all registered by create_app().

`g` can be read after `client.get(...)` returns: tests/conftest.py holds one app context for the whole run, and Flask
pushes a fresh one for a request only when the current one belongs to another app, so g.nonce, g.site, g.admin_ids and
g._login_user stay. `db_session` clears `g` before each test that uses it, so nothing leaks into those.
"""

from datetime import datetime

import logging
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from flask import g, render_template_string
from flask.globals import app_ctx as app_ctx_proxy
from sqlalchemy import text

from app import db, request_hooks
from app.request_hooks import PERMISSIONS_POLICY
from app.models import Role, Settings, Site
from app.rsa_keys import RsaKeys
from app.utils import etag_stamp, site_last_active, get_site_as_dict, set_setting
from tests.factories import a_keypair, make_community, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site')


def login(client, user):
    """Log a user in the way flask-login reads it back, without a real POST."""
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def test_a_page_renders_under_test(app, db_session):
    make_instance('test.piefed.local', software='piefed')

    with app.test_client() as client:
        response = client.get('/')

    assert response.status_code in (200, 302)


def test_options_request_short_circuits_before_the_route(app, db_session):
    """Flask's own OPTIONS answer for '/' is also an empty 200 with the same CORS headers, but it lists the route's
    methods in 'Allow'. That header's absence is what shows before_request answered.
    """
    with app.test_client() as client:
        response = client.options('/')

    assert response.status_code == 200
    assert response.headers['Access-Control-Allow-Origin'] == app.config.get('CORS_ALLOW_ORIGIN', '*')
    assert response.headers['Access-Control-Allow-Methods'] == 'GET, POST, PUT, PATCH, DELETE, OPTIONS'
    assert 'Allow' not in response.headers
    assert response.data == b''


def test_normal_request_sets_nonce_locale_and_low_bandwidth(app, db_session):
    make_instance('test.piefed.local', software='piefed')

    with app.test_client() as client:
        client.get('/')

    assert isinstance(g.nonce, str) and len(g.nonce) > 0
    assert isinstance(g.locale, str) and len(g.locale) > 0
    assert g.low_bandwidth is False


def test_low_bandwidth_cookie_sets_g_low_bandwidth(app, db_session):
    make_instance('test.piefed.local', software='piefed')

    with app.test_client() as client:
        client.set_cookie('low_bandwidth', '1', domain=app.config['SERVER_NAME'])
        client.get('/')

    assert g.low_bandwidth is True


def test_inbox_path_does_not_get_g_site(app, db_session):
    """Deliberate: shared_inbox() sets g.site itself, to increase the chance of duplicate-Activity detection working
    across concurrently-processed requests."""
    with app.test_client() as client:
        # a null body makes shared_inbox() return 400 before it sets g.site itself
        response = client.post('/inbox', data='null', content_type='application/json')

    assert response.status_code == 400
    assert not hasattr(g, 'site')


def test_static_path_does_not_get_g_site(app, db_session):
    with app.test_client() as client:
        response = client.get('/static/browserconfig.xml')

    assert response.status_code == 200
    assert not hasattr(g, 'site')


def test_admin_ids_computed_and_persisted_when_setting_absent(app, db_session):
    """The query always includes user 1, so asserting on that user would pass with a broken query. A second user holds
    the built-in admin role: only the role half of the query puts them in g.admin_ids.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'notadmin', local=True)
    admin = make_user(instance, 'realadmin', local=True)
    admin.roles.append(Role(name='Admin', built_in=True))
    db.session.commit()
    assert admin.id != 1
    assert Settings.query.filter_by(name='admin_ids').first() is None

    with app.test_client() as client:
        client.get('/auth/please_wait')

    assert admin.id in g.admin_ids
    assert Settings.query.filter_by(name='admin_ids').first() is not None


def test_admin_ids_read_from_setting_when_present(app, db_session):
    make_instance('test.piefed.local', software='piefed')
    set_setting('admin_ids', [42])
    db.session.commit()

    with app.test_client() as client:
        client.get('/auth/please_wait')

    # no user has id 42, so computing the list afresh could not give it
    assert g.admin_ids == [42]


def test_authenticated_request_updates_last_seen_and_clears_email_unread_sent(app, db_session):
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'lastseen', local=True)
    old_last_seen = datetime(2020, 1, 1)
    user.last_seen = old_last_seen
    user.email_unread_sent = True
    db.session.commit()

    with app.test_client() as client:
        login(client, user)
        client.get('/auth/please_wait')

    assert user.last_seen > old_last_seen
    assert user.email_unread_sent is False


def test_anonymous_windows_user_agent_sets_font_inter(app, db_session):
    make_instance('test.piefed.local', software='piefed')

    with app.test_client() as client:
        client.get('/', headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})

    assert g._login_user.font == 'inter'


def test_anonymous_non_windows_user_agent_clears_font(app, db_session):
    make_instance('test.piefed.local', software='piefed')

    with app.test_client() as client:
        client.get('/', headers={'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64)'})

    assert g._login_user.font == ''


def test_anonymous_external_referer_is_stored_in_session(app, db_session):
    """Asked of an /auth/ path because after_request drops an anonymous session change on ordinary HTML pages; see
    test_anonymous_html_response_does_not_set_a_session_cookie."""
    with app.test_client() as client:
        client.get('/auth/please_wait', headers={'Referer': 'http://elsewhere.example/page'})
        with client.session_transaction() as session:
            assert session['Referer'] == 'http://elsewhere.example/page'


def test_anonymous_same_server_referer_is_not_stored(app, db_session):
    with app.test_client() as client:
        client.get('/auth/please_wait', headers={'Referer': f"https://{app.config['SERVER_NAME']}/somewhere"})
        with client.session_transaction() as session:
            assert 'Referer' not in session


def test_cors_headers_present_on_a_normal_response(app, db_session):
    with app.test_client() as client:
        response = client.get('/auth/please_wait')

    assert response.headers['Access-Control-Allow-Origin'] == app.config.get('CORS_ALLOW_ORIGIN', '*')
    assert response.headers['Access-Control-Allow-Methods'] == 'GET, POST, PUT, PATCH, DELETE, OPTIONS'
    assert response.headers['Access-Control-Allow-Headers'] == 'Content-Type, Authorization, Accept, User-Agent'


def test_static_path_gets_long_lived_cache_control(app, db_session):
    with app.test_client() as client:
        response = client.get('/static/browserconfig.xml')

    assert response.headers['Cache-Control'] == 'public, max-age=31536000, immutable'


@pytest.mark.parametrize('path, status', [
    ('/static/browserconfig.xml', 200),
    ('/static/images/favicon-32x32.png', 200),
    ('/bootstrap/static/css/bootstrap.min.css', 200),
    ('/static/media/users/no-such-upload.png', 404),
])
def test_static_paths_get_nosniff(app, db_session, path, status):
    """Uploads under /static/media included: a browser must not take one for another type than it is served as."""
    with app.test_client() as client:
        response = client.get(path)

    assert response.status_code == status
    assert response.headers['X-Content-Type-Options'] == 'nosniff'


def test_every_static_script_and_stylesheet_has_the_type_nosniff_requires(app, db_session):
    """Under nosniff a browser refuses a script or stylesheet served as any other type."""
    allowed = {'.js': {'text/javascript', 'application/javascript'}, '.mjs': {'text/javascript'}, '.css': {'text/css'}}
    root = Path(app.static_folder)
    files = [path for path in root.rglob('*') if path.suffix in allowed and 'media' not in path.relative_to(root).parts]
    assert {'.js', '.css'} <= {path.suffix for path in files}

    wrong = {}
    with app.test_client() as client:
        for path in files:
            with client.get(f'/static/{path.relative_to(root).as_posix()}') as response:
                if response.status_code != 200 or response.mimetype not in allowed[path.suffix]:
                    wrong[path.name] = (response.status_code, response.mimetype)
    assert wrong == {}


def test_activity_json_response_does_not_set_a_session_cookie(app, db_session):
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'apuser', local=True)

    with app.test_client() as client:
        # an external Referer marks the session modified; the activity+json branch must still suppress the cookie
        response = client.get(f'/u/{user.user_name}',
                              headers={'Accept': 'application/activity+json',
                                       'Referer': 'http://elsewhere.example/page'})

    assert response.content_type == 'application/activity+json'
    set_cookie_headers = response.headers.getlist('Set-Cookie')
    assert not any('session=' in h for h in set_cookie_headers)


def test_html_response_gets_nosniff_and_deny(app, db_session):
    with app.test_client() as client:
        response = client.get('/auth/please_wait')

    assert response.headers['X-Content-Type-Options'] == 'nosniff'
    assert response.headers['X-Frame-Options'] == 'DENY'


def test_embed_path_does_not_get_x_frame_options(app, db_session, site):
    # a private instance, the default, would redirect an anonymous reader before these headers are set
    site.private_instance = False
    db.session.commit()
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'embedauthor', local=True)
    community = make_community('embedcomm')
    post = make_post(community, user, 'https://test.piefed.local/p/1', title='embed me')

    with app.test_client() as client:
        response = client.get(f'/post/{post.id}/embed')

    assert response.status_code == 200
    assert 'X-Frame-Options' not in response.headers
    # not gated by the embed exemption, so its presence shows the other header is missing because of that exemption
    assert response.headers['X-Content-Type-Options'] == 'nosniff'


def test_the_embed_code_page_may_not_be_framed(app, db_session, site):
    """Only the embed is framed by other sites, not the page a reader copies its code from."""
    site.private_instance = False
    db.session.commit()
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'embedcodeauthor', local=True)
    community = make_community('embedcodecomm')
    post = make_post(community, user, 'https://test.piefed.local/p/2', title='embed my code')

    with app.test_client() as client:
        response = client.get(f'/post/{post.id}/embed_code')

    assert response.status_code == 200
    assert response.headers['X-Frame-Options'] == 'DENY'


@pytest.mark.parametrize('suffix', ['embed', 'embed_code'])
def test_the_embed_pages_scripts_carry_the_nonce(app, db_session, site, suffix):
    """Without the nonce the policy blocks the copy button and the theme script."""
    site.private_instance = False
    db.session.commit()
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, f'nonce{suffix}', local=True)
    community = make_community(f'nonce{suffix}comm')
    post = make_post(community, user, f'https://test.piefed.local/p/{suffix}', title='scripts')

    with app.test_client() as client:
        response = client.get(f'/post/{post.id}/{suffix}')

    assert response.status_code == 200
    assert f"'nonce-{g.nonce}'" in response.headers['Content-Security-Policy']
    # the embed code page shows the code to copy, a script tag included, as text in a textarea
    body = re.sub(r'<textarea\b.*?</textarea>', '', response.get_data(as_text=True), flags=re.S)
    tags = re.findall(r'<script\b[^>]*>', body)
    assert tags
    assert all(f'nonce="{g.nonce}"' in tag for tag in tags), tags


def test_auth_register_path_skips_csp_hsts_and_frame_headers(app, db_session, monkeypatch):
    """The security headers are skipped for any path containing 'auth/register': registration pages go through
    third-party payment and CAPTCHA iframes.

    A path that matches no route takes the same branch without rendering the registration form, whose csrf_token()
    raises with this suite's WTF_CSRF_ENABLED=False.
    """
    monkeypatch.setitem(app.config, 'HTTP_PROTOCOL', 'https')

    with app.test_client() as client:
        response = client.get('/auth/register-nonexistent-path-for-branch-coverage')

    assert response.status_code == 404
    assert 'Content-Security-Policy' not in response.headers
    assert 'Strict-Transport-Security' not in response.headers
    assert 'X-Content-Type-Options' not in response.headers
    assert 'X-Frame-Options' not in response.headers


def test_csp_header_present_for_authenticated_non_htmx_request(app, db_session):
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'cspuser', local=True)

    with app.test_client() as client:
        login(client, user)
        response = client.get('/auth/please_wait')

    assert response.headers['Content-Security-Policy'] == \
        f"script-src 'self' 'nonce-{g.nonce}' 'strict-dynamic'; object-src 'none'; base-uri 'none';"


def test_csp_header_present_for_a_signed_out_reader(app, db_session):
    """The same nonce policy as signed-in pages, and the page's scripts carry that nonce."""
    with app.test_client() as client:
        response = client.get('/auth/please_wait')

    assert response.headers['Content-Security-Policy'] == \
        f"script-src 'self' 'nonce-{g.nonce}' 'strict-dynamic'; object-src 'none'; base-uri 'none';"
    body = response.get_data(as_text=True)
    assert f'nonce="{g.nonce}"' in body


def test_no_csp_header_on_a_signed_out_readers_json(app, db_session):
    with app.test_client() as client:
        response = client.get('/nodeinfo/2.0')

    assert response.status_code == 200
    assert 'Content-Security-Policy' not in response.headers


def test_html_response_gets_the_permissions_and_opener_policies(app, db_session):
    with app.test_client() as client:
        response = client.get('/auth/please_wait')

    assert response.headers['Permissions-Policy'] == PERMISSIONS_POLICY
    for feature in ('camera=()', 'microphone=()', 'geolocation=()', 'payment=()'):
        assert feature in response.headers['Permissions-Policy']
    # the lightbox and video embeds go fullscreen, copy buttons write the clipboard
    assert 'fullscreen' not in PERMISSIONS_POLICY and 'clipboard' not in PERMISSIONS_POLICY
    assert response.headers['Cross-Origin-Opener-Policy'] == 'same-origin'


def test_a_non_html_response_gets_no_opener_policy(app, db_session):
    with app.test_client() as client:
        response = client.get('/nodeinfo/2.0')

    assert response.status_code == 200
    assert not response.content_type.startswith('text/html')
    assert 'Cross-Origin-Opener-Policy' not in response.headers
    assert response.headers['Permissions-Policy'] == PERMISSIONS_POLICY


def test_no_csp_header_for_htmx_request(app, db_session):
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'htmxuser', local=True)

    with app.test_client() as client:
        login(client, user)
        response = client.get('/auth/please_wait', headers={'HX-Request': 'true'})

    assert 'Content-Security-Policy' not in response.headers


def test_no_csp_header_on_a_304_response(app, db_session):
    """index_rss() answers 304 to a signed-in reader too, and a fresh nonce on a 304 would block every inline script of
    the cached HTML the browser replays, which carries the old one.

    The ETag is computed with index_rss()'s own formula, not read off an earlier response: return_304() sends an ETag
    only to anonymous requests.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'etaguser', local=True)
    site = db.session.get(Site, 1)
    # a private instance, the default, refuses the feed before it answers conditionally
    site.private_instance = False
    db.session.commit()
    current_etag = f"home_local_{app.config['SERVER_NAME']}_1_{site_last_active()}"

    with app.test_client() as client:
        login(client, user)
        response = client.get('/index/feed', headers={'If-None-Match': current_etag})

    assert response.status_code == 304
    assert 'Content-Security-Policy' not in response.headers


def test_hsts_header_present_when_protocol_is_https(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'HTTP_PROTOCOL', 'https')

    with app.test_client() as client:
        response = client.get('/auth/please_wait')

    assert response.headers['Strict-Transport-Security'] == 'max-age=63072000; includeSubDomains; preload'


def test_hsts_header_absent_when_protocol_is_not_https(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'HTTP_PROTOCOL', 'http')

    with app.test_client() as client:
        response = client.get('/auth/please_wait')

    assert 'Strict-Transport-Security' not in response.headers


def test_rsl_license_link_present_when_ai_crawlers_not_allowed(app, db_session, monkeypatch):
    """render_template() sets a 'Link' header of its own (preload directives) and after_request adds a second one, so
    getlist() is needed: headers['Link'] gives only the first."""
    monkeypatch.setitem(app.config, 'ALLOW_AI_CRAWLERS', False)

    with app.test_client() as client:
        response = client.get('/auth/please_wait')

    links = response.headers.getlist('Link')
    assert any('rel="license"' in link and f"https://{app.config['SERVER_NAME']}/rsl.xml" in link
              for link in links)


def test_rsl_license_link_absent_when_ai_crawlers_allowed(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'ALLOW_AI_CRAWLERS', True)

    with app.test_client() as client:
        response = client.get('/auth/please_wait')

    links = response.headers.getlist('Link')
    assert not any('rel="license"' in link for link in links)


def test_api_paths_get_no_store_cache_control(app, db_session):
    with app.test_client() as client:
        response = client.get('/api/this-path-does-not-exist')

    assert response.status_code == 404
    assert response.headers['Cache-Control'] == 'no-store'


def _make_embeddable_post():
    instance = make_instance('test.piefed.local', software='piefed')
    author = make_user(instance, 'cacheauthor', local=True)
    community = make_community('cachecomm')
    post = make_post(community, author, 'https://test.piefed.local/p/cache', title='cache me')
    return post, instance


def test_authenticated_html_response_gets_no_store_cache_control(app, db_session):
    """Not an /auth/ path: those get no-store from their path alone, which would hide the is_authenticated condition.
    render_template() sets a Cache-Control only for anonymous readers, so after_request's setdefault applies here."""
    post, instance = _make_embeddable_post()
    viewer = make_user(instance, 'cacheviewer', local=True)

    with app.test_client() as client:
        login(client, viewer)
        response = client.get(f'/post/{post.id}/embed')

    assert response.headers['Cache-Control'] == 'no-store, no-cache, must-revalidate, private'


def test_anonymous_html_response_does_not_set_a_session_cookie(app, db_session):
    """A session cookie would make the page uncacheable. The external Referer writes session['Referer'], which would
    set one if after_request did not mark the session unmodified."""
    post, _instance = _make_embeddable_post()

    with app.test_client() as client:
        response = client.get(f'/post/{post.id}/embed',
                              headers={'Referer': 'http://elsewhere.example/page'})

    assert response.content_type.startswith('text/html')
    set_cookie_headers = response.headers.getlist('Set-Cookie')
    assert not any('session=' in h for h in set_cookie_headers)


def test_html_response_vary_includes_accept_language_and_cookie(app, db_session):
    """Needs a logged-in client: StripCookieVaryForAnonymous (app/__init__.py) takes 'Cookie' back out of Vary for
    requests with no session cookie."""
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'varyuser', local=True)

    with app.test_client() as client:
        login(client, user)  # session_transaction() writes the cookie into the jar immediately
        response = client.get('/auth/please_wait')

    assert 'Accept-Language' in response.headers['Vary']
    assert 'Cookie' in response.headers['Vary']


def test_after_request_runs_before_flask_compress(app):
    """Flask runs after_request callbacks in reverse registration order, so ours must be registered last to run first:
    Flask-Compress then appends Accept-Encoding to the Vary header ours merged, rather than the two clobbering each
    other. Moving register_request_hooks(app) up beside the init_app() calls in create_app() would silently flip that.
    """
    funcs = app.after_request_funcs[None]

    assert funcs[-1].__module__ == 'app.request_hooks', (
        "app/request_hooks.py's after_request must be the LAST-registered "
        "after_request callback so it runs FIRST (Flask runs these in reverse "
        "registration order)."
    )
    assert any(f.__module__.startswith('flask_compress') for f in funcs[:-1]), (
        'Flask-Compress must be registered before app/request_hooks.py, so its '
        'after_request runs AFTER ours.'
    )


def test_context_processor_supplies_nonce_from_g(app, db_session):
    with app.test_request_context('/'):
        g.nonce = 'test-nonce-value'
        rendered = render_template_string('{{ nonce }}')

    assert rendered == 'test-nonce-value'


def test_context_processor_nonce_falls_back_to_none_without_g(app, db_session):
    with app.test_request_context('/'):
        rendered = render_template_string('{{ nonce }}')

    assert rendered == 'None'


def test_context_processor_site_falls_back_to_none_without_g(app, db_session):
    with app.test_request_context('/'):
        rendered = render_template_string('{{ site }}')

    assert rendered == 'None'


def test_context_processor_supplies_site_from_g(app, db_session):
    make_instance('test.piefed.local', software='piefed')

    with app.test_request_context('/'):
        g.site = Site(**get_site_as_dict())
        rendered = render_template_string('{{ site.name }}')

    assert rendered == 'Test Site'


def test_a_missing_site_row_is_created_with_defaults_and_a_warning(app, db_session, caplog):
    """before_request reads the row for every view, so without it no request could be served."""
    db.session.execute(text('DELETE FROM "site"'))
    db.session.commit()
    assert db.session.get(Site, 1) is None

    with app.test_request_context('/'):
        with patch.object(app.logger, 'warning') as warned:
            site = get_site_as_dict()

    assert site['id'] == 1
    assert db.session.get(Site, 1) is not None
    assert warned.call_count == 1


def test_a_missing_site_row_is_created_with_a_keypair(app, db_session):
    """The Site row is the instance actor, and its keypair signs the instance's fetches; without one the actor publishes
    `publicKeyPem: null`."""
    db.session.execute(text('DELETE FROM "site"'))
    db.session.commit()

    with app.test_request_context('/'):
        site = get_site_as_dict()

    row = db.session.get(Site, 1)
    assert row.private_key.startswith('-----BEGIN') and row.public_key.startswith('-----BEGIN')
    assert site['public_key'] == row.public_key


def test_a_keyless_site_row_is_given_a_keypair(app, db_session):
    """Nothing else ever fills a keyless row, so the instance actor would go on publishing `publicKeyPem: null`."""
    row = db.session.get(Site, 1)
    row.private_key = row.public_key = None
    db.session.commit()

    with app.test_request_context('/'):
        site = get_site_as_dict()

    db.session.refresh(row)
    assert row.private_key.startswith('-----BEGIN PRIVATE KEY') and row.public_key.startswith('-----BEGIN PUBLIC KEY')
    assert site['public_key'] == row.public_key
    assert RsaKeys.public_key_for(row.private_key) == row.public_key


def test_a_site_row_with_only_its_private_key_gets_that_keys_public_half(app, db_session):
    """The private key is what the instance has signed with, so it is kept and its public half derived."""
    private_key, public_key = a_keypair()
    row = db.session.get(Site, 1)
    row.private_key, row.public_key = private_key, None
    db.session.commit()

    with app.test_request_context('/'):
        get_site_as_dict()

    db.session.refresh(row)
    assert (row.private_key, row.public_key) == (private_key, public_key)


def test_a_published_public_key_is_never_replaced(app, db_session):
    """Peers may hold the public key already; a new pair would make every fetch they verify against it fail."""
    _private_key, public_key = a_keypair()
    row = db.session.get(Site, 1)
    row.private_key, row.public_key = None, public_key
    db.session.commit()

    with app.test_request_context('/'):
        get_site_as_dict()

    db.session.refresh(row)
    assert (row.private_key, row.public_key) == (None, public_key)


def test_a_site_row_with_keys_keeps_them(app, db_session):
    row = db.session.get(Site, 1)
    before = (row.private_key, row.public_key)

    with app.test_request_context('/'):
        get_site_as_dict()

    db.session.refresh(row)
    assert (row.private_key, row.public_key) == before and before[0]


def test_jinja_globals_and_filters_are_registered(app):
    """A template that calls a global or filter nobody registered raises only when it renders, so the names are checked
    here. Compared with >= because Flask adds its own, and the module registers more than these.
    """
    expected_globals = {
        'len', 'digits', 'str', 'shorten_number', 'community_membership',
        'feed_membership', 'json_loads', 'user_access', 'role_access',
        'ap_datetime', 'can_upvote', 'can_downvote', 'can_upload_video', 'can_upload_audio',
        'show_explore', 'in_sorted_list', 'theme', 'file_exists',
        'first_paragraph', 'ngettext', 'html_to_text', 'csrf_token',
        'debug_checkpoint', 'compaction_level', 'humanize_number',
        'round_invisible_digits', 'localize_datetime', 'display_back_button',
        'favorite_communities',
    }
    expected_filters = {
        'community_links', 'feed_links', 'person_links', 'shorten',
        'shorten_url', 'remove_images', 'human_filesize',
    }

    assert set(app.jinja_env.globals) >= expected_globals
    assert set(app.jinja_env.filters) >= expected_filters


def test_teardown_removes_the_session_for_the_popped_context(app, db_session):
    """The combined effect of our teardown and Flask-SQLAlchemy's own, which removes the session by itself; only the
    next test exercises ours alone.
    """
    with app.app_context():
        key = id(app_ctx_proxy._get_current_object())
        db.session.execute(text('SELECT 1'))
        assert key in db.session.registry.registry

    assert key not in db.session.registry.registry


def test_teardown_rolls_back_then_removes_on_exception(app, db_session, monkeypatch):
    """Teardown callbacks run in reverse registration order: ours rolls back and removes, then Flask-SQLAlchemy's own
    removes again, harmlessly, hence the second 'remove'. The rollback is what only ours provides."""
    calls = []
    monkeypatch.setattr(db.session, 'rollback', lambda: calls.append('rollback'))
    monkeypatch.setattr(db.session, 'remove', lambda: calls.append('remove'))

    with pytest.raises(RuntimeError):
        with app.app_context():
            raise RuntimeError('boom')

    assert calls == ['rollback', 'remove', 'remove']


def test_shell_context_processor_returns_db_and_app(app, db_session):
    make_shell_context = next(
        f for f in app.shell_context_processors if f.__name__ == 'make_shell_context'
    )

    assert make_shell_context() == {'db': db, 'app': app}


@pytest.fixture
def captured(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


def scan_lines(caplog):
    """The `scan:` lines logged for fail2ban when a probe path is answered 4xx."""
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith('scan:')]


@pytest.mark.parametrize('path', ['/wp-login.php', '/.env', '/phpmyadmin/', '/cgi-bin/x', '/xmlrpc.php'])
def test_a_probe_answered_4xx_logs_one_line(app, db_session, captured, path):
    app.test_client().get(path, environ_base={'REMOTE_ADDR': '203.0.113.9'})
    assert scan_lines(captured) == ['scan: probe refused ip=203.0.113.9']


@pytest.mark.parametrize('site, logged', [('cross-site', False), ('same-site', False), ('same-origin', False),
                                          ('none', True)])
def test_a_probe_logs_only_when_not_page_initiated(app, db_session, captured, site, logged):
    app.test_client().get('/.env', headers={'Sec-Fetch-Site': site})
    assert bool(scan_lines(captured)) is logged


def test_a_non_probe_404_and_an_inner_wp_path_log_nothing(app, db_session, captured):
    client = app.test_client()
    client.get('/no-such-page')
    client.get('/c/wp-fans')
    assert not scan_lines(captured)


def test_a_probe_path_answered_200_logs_nothing(app, db_session, captured, monkeypatch):
    monkeypatch.setattr(request_hooks, 'PROBE_PATH_RE', re.compile(r'/robots'))   # a real path that answers 200
    response = app.test_client().get('/robots.txt')
    assert response.status_code == 200
    assert not scan_lines(captured)
