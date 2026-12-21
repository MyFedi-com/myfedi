"""The public pages this instance serves to anyone: robots.txt, security.txt,
the sitemap, the licensing file, the PWA manifest, the service worker, the
instance actor, and the static pages beside them.

Sub-project 86, slice A -- `app/main/routes.py`'s public surface. These are
the endpoints a crawler, a fediverse peer or a browser reaches without an
account, and none of them had a test.
"""
import html
import json
from datetime import datetime

import pytest
from flask import current_app, g

from app import cache, db
from app.constants import POST_STATUS_REVIEWING
from app.models import CmsPage, Instance, Site
from tests.factories import make_community, make_post, make_user


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    return SimpleNamespace(client=app.test_client(), site=g.site,
                           reader=api_baseline.user3,
                           baseline=api_baseline)


class TestWhatCrawlersAskFor:
    def test_robots_txt(self, env):
        response = env.client.get('/robots.txt')
        assert response.status_code == 200
        assert response.mimetype == 'text/plain'

    def test_security_txt_names_the_domains_own_contact(self, env):
        """RFC 9116: Contact and Expires are required. The contact is this
        domain's Site page address, never a fixed one (the template used to
        name upstream's)."""
        from datetime import datetime, timedelta, timezone
        from app import cache
        from app.models import default_config
        from app.storefront import clear_domain_cache
        default_config().contact_email = '  security@piefed.example '
        db.session.commit()
        clear_domain_cache()
        cache.clear()
        response = env.client.get('/.well-known/security.txt')
        assert response.status_code == 200
        assert response.mimetype == 'text/plain'
        fields = dict(line.split(': ', 1) for line in
                      response.get_data(as_text=True).splitlines())
        assert fields['Contact'] == 'mailto:security@piefed.example'
        assert fields['Canonical'] == (
            f"https://{current_app.config['SERVER_NAME']}"
            '/.well-known/security.txt')
        assert fields['Preferred-Languages'] == 'en'
        expires = datetime.strptime(fields['Expires'], '%Y-%m-%dT%H:%M:%SZ')
        ahead = expires - datetime.now(timezone.utc).replace(tzinfo=None)
        assert timedelta(days=179) < ahead <= timedelta(days=180)
        assert 'piefed.social' not in response.get_data(as_text=True)

    def test_no_security_txt_without_a_contact(self, env):
        from app import cache
        from app.models import default_config
        from app.storefront import clear_domain_cache
        default_config().contact_email = ''
        db.session.commit()
        clear_domain_cache()
        cache.clear()
        assert env.client.get('/.well-known/security.txt').status_code == 404

    def test_a_sister_domain_never_publishes_the_default_domains_contact(
            self, app, env):
        from app import cache
        from app.models import SiteDomain, default_config
        from app.storefront import clear_domain_cache
        sister = SiteDomain(domain='sister.example', scheme='https',
                            federates=True)
        db.session.add(sister)
        default_config().contact_email = 'first@piefed.example'
        db.session.commit()
        clear_domain_cache()
        cache.clear()
        client = app.test_client()
        url = '/.well-known/security.txt'
        assert client.get(url, base_url='https://sister.example').status_code == 404
        sister.config().contact_email = 'https://sister.example/contact'
        db.session.commit()
        clear_domain_cache()
        cache.clear()
        response = client.get(url, base_url='https://sister.example')
        body = response.get_data(as_text=True)
        assert 'Contact: https://sister.example/contact\n' in body
        assert 'Canonical: https://sister.example/.well-known/security.txt' in body


@pytest.mark.parametrize('stored, contact', [
    ('admin@piefed.example', 'mailto:admin@piefed.example'),
    ('mailto:admin@piefed.example', 'mailto:admin@piefed.example'),
    ('MAILTO:admin@piefed.example', 'mailto:admin@piefed.example'),
    ('https://piefed.example/security', 'https://piefed.example/security'),
    (None, None),
    ('', None),
    ('   ', None),
    ('admin@piefed.example\nExpires: 2099-01-01T00:00:00Z', None),   # field injection
    ('admin @piefed.example', None),
    ('http://piefed.example/security', None),   # RFC 9116: https only
    ('javascript:alert(1)', None),
    ('not an address', None),
    ('admin@localhost', None),
    ('@piefed.example', None),
    ('admin@', None),
    ('admin@piefed.example/x', None),
])
def test_what_a_site_contact_becomes_in_security_txt(stored, contact):
    from app.main.routes import security_contact
    assert security_contact(stored) == contact


class TestWhatBrowsersAskFor:
    @pytest.mark.parametrize('path', ['/manifest.json',
                                      '/static/manifest.json'])
    def test_the_manifest(self, env, path):
        response = env.client.get(path)
        assert response.status_code == 200
        assert json.loads(response.get_data(as_text=True))['name']

    def test_the_keyboard_shortcuts_page(self, env):
        assert env.client.get('/keyboard_shortcuts').status_code == 200


def canonical_of(body):
    import re
    link = re.search(r'<link rel="canonical" href="([^"]+)"', body)
    og = re.search(r'<meta property="og:url" content="([^"]+)"', body)
    assert link and og and link.group(1) == og.group(1)
    return html.unescape(link.group(1))


class TestTheHomePageCanonical:
    """The home page names one URL for search engines, so its sort, filter and stray query strings do not look like
    many pages to a search engine."""

    @pytest.mark.parametrize('path, expected', [
        ('/', '/'),
        ('/home', '/'),
        ('/?foo=1&result_id=abc', '/'),
        ('/?page=0', '/'),
        ('/home/new', '/home/new'),
        ('/home/new/all', '/home/new/all'),
        ('/home/top/all?page=2', '/home/top/all?page=2'),
        ('/home/new/all?tag=cats&page=3&utm_source=x', '/home/new/all?page=3&tag=cats'),
    ])
    def test_it_names_itself_on_the_default_domain(self, env, path, expected):
        body = env.client.get(path).get_data(as_text=True)
        assert canonical_of(body) == f"https://{current_app.config['SERVER_NAME']}{expected}"


def a_sister(domain='sister.example', **columns):
    from app.models import SiteDomain
    from app.storefront import clear_domain_cache
    sister = SiteDomain(domain=domain, scheme='https', federates=True, **columns)
    db.session.add(sister)
    db.session.commit()
    clear_domain_cache()
    cache.clear()
    return sister


class TestTheSitePagesOnASisterDomain:
    """Every hosted domain serves the site's own pages alike, so each named itself and search engines filed one copy
    per domain, splitting the site's standing between them. A sister domain's copy now names the default domain's
    page as canonical (owner ruling 2026-12-20)."""

    @pytest.mark.parametrize('path, expected', [
        ('/', '/'),
        ('/home/new/all?tag=cats&page=3', '/home/new/all?page=3&tag=cats'),
        ('/about', '/about'),
        ('/communities', '/communities'),
        ('/communities?page=2', '/communities?page=2'),
        ('/help', '/help'),
    ])
    def test_its_site_pages_name_the_default_domain(self, app, env, path, expected):
        db.session.add(CmsPage(url='/help', title='Help', body='hello', body_html='<p>hello</p>'))
        db.session.commit()
        a_sister()
        body = app.test_client().get(path, base_url='https://sister.example').get_data(as_text=True)
        assert canonical_of(body) == f"https://{current_app.config['SERVER_NAME']}{expected}"

    def test_a_default_domain_the_admin_chose_is_the_one_named(self, app, env):
        """The default domain need not be the primary one (spec 2026-12-05-default-domain-design.md): then even the
        primary domain's copy names the chosen default's page."""
        chosen = a_sister('chosen.example')
        db.session.get(Site, 1).default_domain_id = chosen.id
        db.session.commit()
        from app.storefront import clear_domain_cache
        clear_domain_cache()
        cache.clear()
        body = app.test_client().get('/about').get_data(as_text=True)
        assert canonical_of(body) == 'https://chosen.example/about'


class TestTheStaticPages:
    def test_the_about_page(self, env):
        response = env.client.get('/about')
        assert response.status_code == 200

    def test_the_about_page_can_be_replaced_by_a_cms_page(self, env):
        db.session.add(CmsPage(url='/about', title='About us',
                               body='<p>hello</p>', body_html='<p>hello</p>'))
        db.session.commit()
        response = env.client.get('/about')
        assert response.status_code == 200

    def test_the_about_page_describes_itself_to_search_and_previews(self, env):
        """It had no description, no canonical link, the bare site name as
        its title and a relative og:image, which link previews ignore."""
        import re
        body = env.client.get('/about').data.decode()
        title = re.search(r'<title>(.*?)</title>', body).group(1)
        assert title.startswith('About ')
        assert re.search(r'<link rel="canonical" href="https?://[^"]+/about"', body)
        assert re.search(r'<meta name="description" content="[^"]*"', body)
        assert f'<meta property="og:title" content="{title}"' in body
        assert re.search(r'<meta property="og:url" content="https?://[^"]+/about"', body)
        assert re.search(r'<meta property="og:image" content="https?://', body)

    def test_with_no_tagline_or_sidebar_the_description_states_the_facts(self, env):
        body = env.client.get('/about').data.decode()
        assert 'is a PieFed instance with ' in body.split('<meta name="description" content="', 1)[1].split('"', 1)[0]

    def test_a_cms_about_page_gives_its_own_words_as_the_description(self, env):
        db.session.add(CmsPage(url='/about', title='About us',
                               body='We host forums.', body_html='<p>We host forums.</p>'))
        db.session.commit()
        body = env.client.get('/about').data.decode()
        assert '<meta name="description" content="We host forums."' in body
        assert '<meta property="og:description" content="We host forums."' in body

    def test_the_privacy_page(self, env):
        response = env.client.get('/privacy')
        assert response.status_code == 200

    def test_a_cms_privacy_page_is_served_instead(self, env):
        db.session.add(CmsPage(url='/privacy', title='Privacy',
                               body='ours', body_html='<p>ours</p>'))
        db.session.commit()
        response = env.client.get('/privacy')
        assert response.status_code == 200
        assert 'ours' in response.get_data(as_text=True)

    def test_the_login_link_redirects_to_the_real_one(self, env):
        response = env.client.get('/login')
        assert response.status_code == 302
        assert '/auth/login' in response.headers['Location']


class TestTheInstanceActor:
    def test_the_actor(self, env):
        response = env.client.get('/actor')
        assert response.status_code == 200
        assert response.content_type == 'application/activity+json'
        actor = response.get_json()
        assert actor['type'] == 'Application'
        assert actor['id'].endswith('/actor')
        assert actor['publicKey']['owner'] == actor['id']
        assert actor['endpoints']['sharedInbox'].endswith('/inbox')

    def test_the_actor_carries_the_instance_key(self, env):
        env.site.public_key = 'a public key'
        db.session.commit()
        actor = env.client.get('/actor').get_json()
        assert actor['publicKey']['publicKeyPem'] == 'a public key'

    def test_the_actor_has_a_name(self, env):
        """Castopod builds a stored actor from `$actorPayload->name` with no property check
        (modules/Fediverse/Helpers/fediverse_helper.php, create_actor_from_uri). Under its
        production error_reporting a missing `name` is a warning turned exception, so a Follow
        from an actor without one is refused before it is accepted (interop D24 proactive sync)."""
        actor = env.client.get('/actor').get_json()
        assert isinstance(actor.get('name'), str) and actor['name']

    @pytest.mark.parametrize('path', ['/actor', '/'])
    def test_each_instance_actor_says_when_the_site_was_created(self, env, path):
        """Lemmy 0.19's `Instance` type requires `published`: without it Lemmy cannot read the actor at all
        (tests/test_ap_contract_lemmy_served.py)."""
        env.site.created_at = datetime(2025, 3, 4, 5, 6, 7)
        db.session.commit()
        cache.clear()
        actor = env.client.get(path, headers={'Accept': 'application/activity+json'}).get_json()
        assert actor['published'] == '2025-03-04T05:06:07+00:00'

    @pytest.mark.parametrize('path', ['/actor', '/'])
    def test_a_site_with_no_dates_leaves_them_out_instead_of_failing(self, env, path):
        """A `Site()` never saved has neither date; `ap_datetime(None)` raised, so the document every peer fetches
        first answered 500."""
        env.site.created_at = env.site.updated = None
        cache.clear()
        response = env.client.get(path, headers={'Accept': 'application/activity+json'})
        assert response.status_code == 200
        assert 'published' not in response.get_json() and 'updated' not in response.get_json()


class TestTheDiagnosticEndpoints:
    """Every `/test_*` route is `@debug_mode_only`, which is a 403 in
    production. These rows are what says so."""

    @pytest.mark.parametrize('path', [
        '/test', '/test_email', '/test_redis', '/test_ip', '/test_s3',
        '/test_hashing', '/test_ldap', '/test_ldap_login',
        '/test_libretranslate',
    ])
    def test_a_diagnostic_endpoint_is_closed_in_production(self, env, path):
        assert env.client.get(path).status_code == 403

    @pytest.mark.parametrize('path', ['/find_voters', '/replay_inbox'])
    def test_an_endpoint_that_needs_an_account(self, env, path):
        response = env.client.get(path)
        assert response.status_code in (302, 401, 403)
