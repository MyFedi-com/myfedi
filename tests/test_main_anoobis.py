"""The bot challenge page, `anoobis` in app/main/routes.py. A visitor arrives with `?next=<path>` and once the page's
script has solved the challenge the browser is sent there, so any value this route accepts is where an anonymous visitor
goes. It must accept exactly what `is_safe_redirect_target` does, the one check that the site's other redirects use.
"""
import re

import pytest
from flask import current_app, g

from app import db
from app.models import Site, SiteDomain
from app.storefront import clear_domain_cache
from app.utils import is_safe_redirect_target


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    db.session.commit()
    return SimpleNamespace(client=app.test_client(), site=site,
                           host=current_app.config['SERVER_NAME'])


def served(env, next_value):
    return env.client.get('/anoobis', query_string={'next': next_value})


class TestTheFourBypasses:
    """furl reads each of these as having no host, but a browser goes to evil.test: it reads a backslash as a slash,
    and `http:evil.test` as an absolute URL.
    """

    @pytest.mark.parametrize('next_value', [
        '\\\\evil.test/x',
        '/\\evil.test',
        'https:/\\evil.test',
        'http:evil.test',
    ])
    def test_it_is_refused(self, env, next_value):
        assert served(env, next_value).status_code == 403

    @pytest.mark.parametrize('next_value', [
        '\\\\evil.test/x',
        '/\\evil.test',
        'https:/\\evil.test',
        'http:evil.test',
    ])
    def test_the_value_never_reaches_the_page(self, env, next_value):
        response = served(env, next_value)

        assert b'evil.test' not in response.data


class TestWhatWasAlreadyRefused:
    """Values that name another site or a scheme that is not http."""
    @pytest.mark.parametrize('next_value', [
        'https://evil.test/',
        '//evil.test/x',
        '////evil.test',
        'javascript:alert(1)',
        'data:text/html,<script>alert(1)</script>',
        'https://test.piefed.local.evil.test/',
        'https://evil.test/?x=test.piefed.local',
    ])
    def test_it_is_still_refused(self, env, next_value):
        assert served(env, next_value).status_code == 403


class TestWhatMustStillWork:
    """Values the site itself may send, and a missing or empty one."""
    def test_the_path_check_anoobis_sends(self, env):
        """`check_anoobis` sends `request.path`, so the site itself only ever produces a path."""
        response = served(env, '/c/news')

        assert response.status_code == 200
        assert b'/c/news' in response.data

    @pytest.mark.parametrize('next_value', ['/', '/post/1', '/c/news?page=2',
                                            '/search?q=x'])
    def test_a_relative_path(self, env, next_value):
        assert served(env, next_value).status_code == 200

    def test_this_servers_own_absolute_url(self, env):
        assert served(env, f'https://{env.host}/c/news').status_code == 200

    def test_no_next_at_all_is_an_empty_answer(self, env):
        response = env.client.get('/anoobis')

        assert response.status_code == 200
        assert response.data == b''

    def test_an_empty_next_is_refused(self, env):
        assert served(env, '').status_code == 403


class TestTheRouteAgreesWithTheCanonicalCheck:
    """A second check of its own would drift from the shared one, so the two answers must match for every value."""

    VALUES = [
        '/', '/c/news', '/post/1?x=1', '/search?q=%23tag', '#frag', '?x=1',
        'relative/path',
        'https://test.piefed.local/x', 'http://test.piefed.local/x',
        'https://evil.test/', '//evil.test/x', '////evil.test',
        '\\\\evil.test/x', '/\\evil.test', 'https:/\\evil.test', 'http:evil.test',
        'javascript:alert(1)', 'data:text/plain,x', 'ftp://evil.test/',
        'https://test.piefed.local@evil.test/', 'https://evil.test\\@test.piefed.local/',
        'http://[', 'http://[zzz]', 'https://test.piefed.local:8443/x',
        'https://test.piefed.local\t/x',
    ]

    @pytest.mark.parametrize('next_value', VALUES)
    def test_the_two_answers_match(self, env, next_value):
        route_allows = served(env, next_value).status_code == 200

        with current_app.test_request_context():
            canonical = is_safe_redirect_target(next_value)

        assert route_allows == canonical, next_value


class TestThePageItself:
    """What the page gives its script."""
    def test_the_challenge_is_rendered_for_the_script(self, env, monkeypatch):
        """The script (app/static/js/anoobis.js) needs all of these. Without them the visitor could not get past the
        page.
        """
        monkeypatch.setitem(current_app.config, 'ANOOBIS_DIFFICULTY_DESKTOP', 17)

        html = served(env, '/c/news').get_data(as_text=True)

        assert re.search(r'data-token="[^"]{20,}" data-salt="[0-9a-f]{32}"\s+data-bits="17" '
                         r'data-next="/c/news" data-pass="/anoobis/pass"', html)
        assert 'js/anoobis.js' in html and 'noscript' in html

    def test_without_an_onion_domain_none_is_offered(self, env):
        assert '.onion' not in served(env, '/c/news').get_data(as_text=True)

    @pytest.mark.parametrize('next_value, path', [
        ('/post/5?page=2', '/post/5?page=2'), ('/c/news?page=2', '/c/news@test.piefed.local?page=2'),
        ('/c/news/p/5/a-title', '/c/news@test.piefed.local/p/5/a-title'), ('/u/alice', '/u/alice@test.piefed.local'),
        ('/f/daily', '/f/daily@test.piefed.local'), ('/c/news@peer.example', '/c/news@peer.example'),
        ('/c/news%40peer.example', '/c/news%40peer.example'), ('/community/news/submit', '/'),
        ('/community/news@peer.example/submit', '/community/news@peer.example/submit'),
        ('?x=1', '/'), ('https://test.piefed.local/c/news', '/')])
    def test_the_onion_is_offered_without_script_and_when_the_check_fails(self, env, next_value, path):
        db.session.add(SiteDomain(domain='abc.onion', scheme='http', federates=False, is_onion=True))
        db.session.commit()
        clear_domain_cache()

        html = served(env, next_value).get_data(as_text=True)

        link = f'<a href="http://abc.onion{path}" data-onion-offer>http://abc.onion{path}</a>'
        assert html.count(link) == 2
        assert link in re.search(r'<noscript>.*?</noscript>', html, re.DOTALL).group()
        assert link in re.search(r'<p id="anoobis-failed" hidden>.*?</p>', html, re.DOTALL).group()

    def test_another_domain_of_ours_offers_the_onion_too(self, env):
        """A page moves links to our other hosts onto its own domain, but not this one."""
        db.session.add_all([SiteDomain(domain='abc.onion', scheme='http', federates=False, is_onion=True),
                            SiteDomain(domain='sister.example', scheme='https', federates=True)])
        db.session.commit()
        clear_domain_cache()

        html = env.client.get('/anoobis', query_string={'next': '/c/news'},
                              base_url='https://sister.example').get_data(as_text=True)

        assert html.count('href="http://abc.onion/c/news@sister.example"') == 2
