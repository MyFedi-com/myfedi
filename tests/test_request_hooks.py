"""Coverage for app/request_hooks.py.

Before this wiring moved into create_app(), no test could render a page: the
context processor, jinja globals and before_request lived in pyfedi.py, outside
the factory, so a test app had none of them and any render raised
AttributeError: site.

Every test here asserts on something observable: a response header, a `g`
value, a session value read back through the test client's cookie jar, a
rendered string, or a return value -- never just "the line executed".

A note on inspecting `g` after a test-client request: `tests/conftest.py` holds
one session-scoped app context for the whole test run, and Flask's
RequestContext.push() only pushes a fresh app context (with a fresh `g`) when
the current one belongs to a different app. Every test-client request in this
suite reuses that one app context, so `g` is not torn down when the request
context pops -- whatever before_request/after_request left on `g` (g.nonce,
g.site, g.admin_ids, g._login_user, ...) is still readable from the test after
`client.get(...)` returns. `db_session` clears `g.__dict__` before every test,
so this never leaks between tests.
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


# ---------------------------------------------------------------------------
# Step 1: the deliverable itself
# ---------------------------------------------------------------------------

def test_a_page_renders_under_test(app, db_session):
    """The point of the whole change: a route renders in the test app."""
    make_instance('test.piefed.local', software='piefed')

    with app.test_client() as client:
        response = client.get('/')

    assert response.status_code in (200, 302)


# ---------------------------------------------------------------------------
# before_request
# ---------------------------------------------------------------------------

def test_options_request_short_circuits_before_the_route(app, db_session):
    """OPTIONS gets the CORS preflight response, and never reaches index().

    '/' is registered with methods=['HEAD', 'GET'] (app/main/routes.py), so if
    before_request's own OPTIONS block were deleted, Flask would fall back to
    its own automatic OPTIONS handling (make_default_options_response()) --
    also a 200 with an empty body, and (via after_request, which runs
    regardless of who produced the response) the same three CORS headers
    below. What Flask's default OPTIONS response carries that
    before_request's does not is an 'Allow' header listing the route's
    methods; its absence is what actually discriminates this response as
    before_request's, not Flask's fallback.
    """
    with app.test_client() as client:
        response = client.options('/')

    assert response.status_code == 200
    assert response.headers['Access-Control-Allow-Origin'] == app.config.get('CORS_ALLOW_ORIGIN', '*')
    assert response.headers['Access-Control-Allow-Methods'] == 'GET, POST, PUT, PATCH, DELETE, OPTIONS'
    assert 'Allow' not in response.headers
    # An empty body proves before_request's own make_response('', 200) was returned
    # and index() -- which renders a full HTML page -- never ran.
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
    """Deliberate: shared_inbox() sets g.site itself, to increase the chance of
    duplicate-Activity detection working across concurrently-processed requests."""
    with app.test_client() as client:
        # request_json is None here, so shared_inbox() returns 400 before it ever
        # sets g.site itself -- what we're checking is that before_request didn't
        # set it either.
        response = client.post('/inbox', data='null', content_type='application/json')

    assert response.status_code == 400
    assert not hasattr(g, 'site')


def test_static_path_does_not_get_g_site(app, db_session):
    with app.test_client() as client:
        response = client.get('/static/browserconfig.xml')

    assert response.status_code == 200
    assert not hasattr(g, 'site')


def test_admin_ids_computed_and_persisted_when_setting_absent(app, db_session):
    """The admin_ids query is `WHERE u.id = 1 UNION SELECT ... JOIN user_role
    ... JOIN role WHERE name = ROLE_ADMIN_NAME`, so user id 1 is unconditionally included
    regardless of role -- asserting an empty list would pass even against a
    completely broken query (an empty table also has no id-1 user). Create a
    non-admin user first, so it claims id 1, and a second, higher-id user with
    the admin role: only if the role-driven half of the query actually runs
    does that second user's id show up in g.admin_ids.

    D481, fixed: the role is matched by NAME, as `is_admin()` matches it, so it
    is created under an id other than ROLE_ADMIN; matching by id would miss it."""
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
    # get_setting() is cached in redis; before_request calls set_setting() to
    # persist what it computed, so a Settings row now exists.
    assert Settings.query.filter_by(name='admin_ids').first() is not None


def test_admin_ids_read_from_setting_when_present(app, db_session):
    make_instance('test.piefed.local', software='piefed')
    set_setting('admin_ids', [42])
    db.session.commit()

    with app.test_client() as client:
        client.get('/auth/please_wait')

    # [42] could only have come from the pre-existing setting: no user with id 42
    # exists, so a fresh computation would not produce it.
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
    """Session changes for an anonymous HTML response only survive on paths
    handled specially in after_request (e.g. /auth/); an ordinary anonymous page
    forces session.modified back to False so no session cookie is set at all --
    see test_anonymous_html_response_is_not_cached below. /auth/please_wait is one of
    the paths that does not do that, so it is used here to observe the write."""
    with app.test_client() as client:
        client.get('/auth/please_wait', headers={'Referer': 'http://elsewhere.example/page'})
        with client.session_transaction() as session:
            assert session['Referer'] == 'http://elsewhere.example/page'


def test_anonymous_same_server_referer_is_not_stored(app, db_session):
    with app.test_client() as client:
        client.get('/auth/please_wait', headers={'Referer': f"https://{app.config['SERVER_NAME']}/somewhere"})
        with client.session_transaction() as session:
            assert 'Referer' not in session


# ---------------------------------------------------------------------------
# after_request
# ---------------------------------------------------------------------------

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
    """Every security header was skipped for static files, uploads under /static/media included, so a browser could
    take an upload for another type than the one it is served as."""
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
        # An external Referer would normally mark the session modified (see
        # test_anonymous_external_referer_is_stored_in_session); the
        # activity+json branch must override that and suppress the cookie.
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
    # D1411. `/post/<id>/embed` is now `@login_required_if_private_instance`, and
    # `Site.private_instance` defaults to True (app/models.py:5017), so an anonymous
    # request is redirected before any of these headers is set. This test is about the
    # X-Frame-Options exclusion for embeds, not about privacy, so it asks for the public
    # instance it always meant.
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
    # X-Content-Type-Options is not gated by the /embed exclusion, so it still
    # shows up here -- confirms this is the /embed branch and not some other
    # reason the header is missing.
    assert response.headers['X-Content-Type-Options'] == 'nosniff'


def test_the_embed_code_page_may_not_be_framed(app, db_session, site):
    """Only the embed is framed by other sites. The exemption was a path test (`'/embed' in path`), which also
    matched `/post/<id>/embed_code`, the page a reader copies the code from."""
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
    """Both pages loaded their scripts without a nonce, so under the policy (a signed-in reader's before, everyone's
    now) the copy button and the theme script were blocked."""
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
    """The whole CSP/HSTS/X-Content-Type-Options/X-Frame-Options block is skipped
    for any path containing 'auth/register' -- registration pages redirect through
    third-party payment/CAPTCHA iframes that this would otherwise interfere with.

    Uses a path that merely contains that substring and matches no route (404),
    rather than the real /auth/register view: that view renders RegistrationForm
    through a template that calls form.csrf_token() the same way login.html does,
    which raises under this suite's WTF_CSRF_ENABLED=False (see the other /auth/
    tests' use of /auth/please_wait instead). The condition being tested here is
    purely a substring check on request.path, so a 404 on a matching path exercises
    the exact same branch without going anywhere near that template."""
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
    """Signed-out pages had no policy at all (an external baseline scan's finding): they get the same nonce policy
    as signed-in ones, and the page's scripts carry that nonce."""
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
    """Under branch coverage, `if not is_htmx and response.status_code != 304`
    (app/request_hooks.py:150) is only ever falsified through is_htmx -- no other
    test in this suite ever produces a 304, so `and response.status_code != 304`
    could be deleted and the 100%-branch-coverage gate would stay green.

    That would matter: app/main/routes.py's index_rss() -- unlike index(),
    show_post() and show_community(), which all gate their 304 on
    current_user.is_anonymous -- returns 304 for ANY request (authenticated or
    not) whose If-None-Match matches. So an authenticated request can reach this
    branch with response.status_code == 304. If the status_code check were gone,
    this hook would attach a FRESH CSP nonce to that 304 while the browser
    replays cached HTML carrying the OLD nonce, blocking every inline script on
    the page.

    The etag is computed here with index_rss()'s exact formula
    (f"home_local_{SERVER_NAME}_{scope}_{etag_stamp(g.site.last_active)}") rather than read off a prior response,
    because return_304() only echoes an ETag response header for anonymous
    requests. etag_stamp() is an md5 of the value, the same in every process;
    the hash() it replaced is salted per process for a datetime, as it is for
    str and bytes.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'etaguser', local=True)
    site = db.session.get(Site, 1)
    # Site.private_instance defaults to True, and index_rss() refuses a private
    # instance BEFORE it answers conditionally -- D1252, where a caller holding
    # an ETag from before the instance was made private was getting a 304 past
    # that check. This test is about the CSP hook rather than the gate, so it
    # opens the door the 304 comes through.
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
    """app/utils.py's render_template() wrapper also sets its own 'Link' header
    (Early-Hints preload directives) on every rendered page, before after_request
    runs. after_request appends to that with response.headers.add(), so the
    response ends up with two separate Link header lines -- getlist() is needed
    to see both; response.headers['Link'] would only return the first one."""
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
    """Uses /post/<id>/embed rather than an /auth/ path: /auth/please_wait gets
    no-store purely because of its path prefix (see after_request), which would
    not isolate the is_authenticated condition this test is about.

    render_template() (app/utils.py) sets its own Cache-Control for anonymous
    responses before after_request runs, but only for anonymous ones -- for an
    authenticated viewer it sets nothing, so after_request's
    setdefault('Cache-Control', ...) is free to apply."""
    post, instance = _make_embeddable_post()
    viewer = make_user(instance, 'cacheviewer', local=True)

    with app.test_client() as client:
        login(client, viewer)
        response = client.get(f'/post/{post.id}/embed')

    assert response.headers['Cache-Control'] == 'no-store, no-cache, must-revalidate, private'


def test_anonymous_html_response_does_not_set_a_session_cookie(app, db_session):
    """The `else` arm for an anonymous, non-/auth/, non-swagger HTML response
    (as opposed to the authenticated/no-store arm covered by
    test_authenticated_html_response_gets_no_store_cache_control) is
    `flask.session.modified = False` -- "don't let flask set a session cookie
    for logged out users". An external Referer on an anonymous request would
    otherwise write session['Referer'] (before_request) and mark the session
    modified, which would normally produce a Set-Cookie; if this line were
    deleted, that cookie would appear. Same technique as
    test_activity_json_response_does_not_set_a_session_cookie, applied to the
    plain-HTML branch instead of the activity+json one."""
    post, _instance = _make_embeddable_post()

    with app.test_client() as client:
        response = client.get(f'/post/{post.id}/embed',
                              headers={'Referer': 'http://elsewhere.example/page'})

    assert response.content_type.startswith('text/html')
    set_cookie_headers = response.headers.getlist('Set-Cookie')
    assert not any('session=' in h for h in set_cookie_headers)


def test_html_response_vary_includes_accept_language_and_cookie(app, db_session):
    """Needs a logged-in client: app/__init__.py's StripCookieVaryForAnonymous WSGI
    middleware strips 'Cookie' back out of Vary for requests with no session cookie
    (so anonymous responses stay cacheable), which would mask the header this hook
    sets if the request were anonymous."""
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'varyuser', local=True)

    with app.test_client() as client:
        login(client, user)  # session_transaction() writes the cookie into the jar immediately
        response = client.get('/auth/please_wait')

    assert 'Accept-Language' in response.headers['Vary']
    assert 'Cookie' in response.headers['Vary']


def test_after_request_runs_before_flask_compress(app):
    """Pins the registration-order guarantee the comment on
    response.vary.update(...) (app/request_hooks.py:174-176) depends on.

    Flask-Compress is registered in app/__init__.py's create_app() via
    compress.init_app(app), before register_request_hooks(app) registers our
    after_request. Flask calls after_request callbacks in REVERSE registration
    order, so registering ours LAST makes it run FIRST -- Flask-Compress then
    runs after it and appends Accept-Encoding to the Vary header our hook just
    merged, rather than the two clobbering each other.

    Previously this ordering was structurally guaranteed: Flask-Compress lived
    in the factory and our hook in a different module that necessarily loaded
    (and therefore registered) later. Now both registrations are calls inside
    the same create_app() function, so nothing stops a future edit from moving
    register_request_hooks(app) up next to the other init_app() calls -- exactly
    the tidy-up that looks harmless and would silently flip this order. This
    test is what would catch that.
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


# ---------------------------------------------------------------------------
# context processor
# ---------------------------------------------------------------------------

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
    """D911, fixed (owner ruling): with no Site row, get_site_as_dict -- run
    by before_request for every view -- dereferenced None and no request at
    all could be served. It now creates Site(id=1) with the model defaults
    and logs a warning."""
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
    """The Site row is the instance actor, and its keypair signs the instance's fetches. A row made here, ahead of
    `flask init-db`, had neither key: the instance actor then published `publicKeyPem: null`."""

    db.session.execute(text('DELETE FROM "site"'))
    db.session.commit()

    with app.test_request_context('/'):
        site = get_site_as_dict()

    row = db.session.get(Site, 1)
    assert row.private_key.startswith('-----BEGIN') and row.public_key.startswith('-----BEGIN')
    assert site['public_key'] == row.public_key


def test_a_keyless_site_row_is_given_a_keypair(app, db_session):
    """A Site row made before 78d58efd3 by get_site_as_dict ahead of `flask init-db` has neither key, and nothing else
    ever fills them: the instance actor kept publishing `publicKeyPem: null`."""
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


# ---------------------------------------------------------------------------
# jinja globals and filters
# ---------------------------------------------------------------------------

def test_jinja_globals_and_filters_are_registered(app):
    """This is the branch's actual deliverable, and until now nothing asserted
    it: register_request_hooks() sets ~24% of the module's significant lines
    wiring up jinja globals/filters, but they were only "covered" by
    create_app() running -- no test checked that any of them actually ended up
    registered. A future edit that dropped e.g. human_filesize,
    round_invisible_digits, favorite_communities or compaction_level would keep
    the 100%-branch-coverage gate green and the suite passing, while recreating
    exactly the class of breakage this branch exists to fix (a template calling
    a global/filter that was never wired up, raising at render time).

    This list is read directly from app/request_hooks.py, not from memory. Uses
    >= rather than == so Flask's own builtin globals/filters, and any future
    additions, do not break this test.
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


# ---------------------------------------------------------------------------
# teardown_appcontext
# ---------------------------------------------------------------------------

def test_teardown_removes_the_session_for_the_popped_context(app, db_session):
    """This asserts the COMBINED effect of shutdown_session (app/request_hooks.py)
    and Flask-SQLAlchemy's own teardown_appcontext (registered by db.init_app(),
    which runs after ours -- teardown callbacks run in reverse registration order).
    It does NOT isolate shutdown_session: deleting shutdown_session outright still
    leaves this test passing, because Flask-SQLAlchemy's own teardown already
    removes the session from the registry on its own. This is an effect-observation
    test, not a regression guard for this hook.

    test_teardown_rolls_back_then_removes_on_exception below, which monkeypatches
    db.session.rollback/remove to record the call sequence, is the only test in
    this suite that actually exercises shutdown_session's own behaviour -- it is
    not a "companion" to this one; it is currently the sole thing protecting the
    hook.
    """
    with app.app_context():
        key = id(app_ctx_proxy._get_current_object())
        db.session.execute(text('SELECT 1'))
        assert key in db.session.registry.registry

    assert key not in db.session.registry.registry


def test_teardown_rolls_back_then_removes_on_exception(app, db_session, monkeypatch):
    """Flask-SQLAlchemy 3.x registers its own teardown_appcontext (db.init_app(),
    called before register_request_hooks() in create_app()) that unconditionally
    calls db.session.remove(). Teardown callbacks run in reverse registration
    order, so ours (rollback-then-remove, only on exception) runs first, then
    Flask-SQLAlchemy's runs and removes again -- hence 'remove' appears twice
    below. That second removal is harmless (scoped_session.remove() is a no-op if
    nothing is registered for the current scope) but it does mean the removal
    half of this hook is redundant; the rollback-before-removing is the only part
    Flask-SQLAlchemy's own teardown does not already provide."""
    calls = []
    monkeypatch.setattr(db.session, 'rollback', lambda: calls.append('rollback'))
    monkeypatch.setattr(db.session, 'remove', lambda: calls.append('remove'))

    with pytest.raises(RuntimeError):
        with app.app_context():
            raise RuntimeError('boom')

    assert calls == ['rollback', 'remove', 'remove']


# ---------------------------------------------------------------------------
# shell_context_processor
# ---------------------------------------------------------------------------

def test_shell_context_processor_returns_db_and_app(app, db_session):
    make_shell_context = next(
        f for f in app.shell_context_processors if f.__name__ == 'make_shell_context'
    )

    assert make_shell_context() == {'db': db, 'app': app}


# ---------------------------------------------------------------------------
# after_request: a probe path answered 4xx logs `scan: probe refused ip=<ip>` for fail2ban
# ---------------------------------------------------------------------------

@pytest.fixture
def captured(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


def scan_lines(caplog):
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
