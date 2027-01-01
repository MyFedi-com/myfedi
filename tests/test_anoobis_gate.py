"""The bot challenge in front of every signed-out page (app/anoobis_gate.py), not only the views decorated with
check_anoobis, and the paths that stay open."""
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from flask import current_app

import app.anoobis as anoobis
from app import anoobis_gate, db
from tests.conftest import forget_login
from tests.factories import make_instance, make_user
from tests.test_anoobis import DESKTOP, on  # noqa: F401 - the fixture

pytestmark = pytest.mark.usefixtures('site')

AP = 'application/activity+json'


def get(app, path, **headers):
    return app.test_client().get(path, headers={'User-Agent': DESKTOP, **headers})


def challenged(response, path):
    return response.status_code == 302 and response.headers['Location'] == f'/anoobis?next={quote(path, safe="/")}'


@pytest.mark.parametrize('path', ['/', '/communities', '/topics', '/explore', '/instances', '/home/new'])
def test_undecorated_pages_are_challenged(on, path):  # noqa: F811
    assert challenged(get(on, path), path)


def test_the_query_comes_back_with_it(on):  # noqa: F811
    response = get(on, '/?page=3&sort=new')
    location = urlsplit(response.headers['Location'])
    assert response.status_code == 302 and location.path == '/anoobis'
    assert parse_qs(location.query)['next'] == ['/?page=3&sort=new']


def test_a_page_no_route_matches_is_challenged(on):  # noqa: F811
    assert challenged(get(on, '/a-cms-page'), '/a-cms-page')


@pytest.mark.parametrize('path, headers', [
    ('/a-cms-page', {'Accept': AP}),  # the 404 handler serves the CMS page whatever is asked for
    ('/nodeinfox', {}),                # not under /nodeinfo/
])
def test_an_unrouted_path_is_not_opened_by_a_header_or_a_lookalike(on, path, headers):  # noqa: F811
    with on.test_request_context(path, headers=headers):
        assert not anoobis_gate._exempt()


@pytest.mark.parametrize('path, headers', [
    ('/auth/login', {}), ('/auth/register', {}), ('/privacy', {}), ('/about', {}), ('/robots.txt', {}),
    ('/anoobis?next=/', {}), ('/.well-known/nodeinfo', {}), ('/nodeinfo/2.0', {}), ('/api/alpha/site', {}),
    ('/api/v1/instance', {}), ('/static/nothing.css', {}), ('/nodeinfo/9.9', {}),
    ('/', {'Accept': AP}),   # the site actor's document for another server
    ('/index/feed', {}), ('/community/news/feed', {}), ('/u/someone', {'Accept': AP}),
    # what a connected account's service fetches
    ('/connections/media/token.jpg', {}), ('/connections/bluesky/client-metadata.json', {}),
    ('/connections/bluesky/jwks.json', {}),
])
def test_what_is_not_a_page_for_a_browser_is_open(on, path, headers):  # noqa: F811
    with on.test_request_context(path, headers=headers):
        assert anoobis_gate._exempt()


def test_an_open_path_is_not_decided(on):  # noqa: F811
    with patch('app.anoobis.decision', side_effect=AssertionError('asked')):
        assert get(on, '/robots.txt').status_code == 200


def test_the_rss_feeds_and_other_token_views_are_open(on):  # noqa: F811
    with on.test_request_context('/'):
        feeds = [endpoint for endpoint, view in current_app.view_functions.items()
                 if getattr(view, 'has_own_login_gate', False)]
    assert feeds
    with on.test_request_context('/'):
        for endpoint in feeds:
            with on.test_request_context('/', method='GET') as context:
                context.request.url_rule = None
                with patch.object(type(context.request), 'endpoint', endpoint):
                    assert anoobis_gate._exempt()


def test_federation_pages_are_guarded_for_browsers_only(on):  # noqa: F811
    with on.test_request_context('/c/news', headers={'Accept': 'text/html'}) as context:
        with patch.object(type(context.request), 'endpoint', 'activitypub.community_profile'):
            assert not anoobis_gate._exempt()
    with on.test_request_context('/c/news', headers={'Accept': AP}) as context:
        with patch.object(type(context.request), 'endpoint', 'activitypub.community_profile'):
            assert anoobis_gate._exempt()
    with on.test_request_context('/inbox') as context:
        with patch.object(type(context.request), 'endpoint', 'activitypub.shared_inbox'):
            assert anoobis_gate._exempt()
    with on.test_request_context('/oauth/x') as context:
        with patch.object(type(context.request), 'endpoint', 'oauth_server.whatever'):
            assert anoobis_gate._exempt()


def test_a_pass_a_member_and_a_post_go_through(on):  # noqa: F811
    client = on.test_client()
    with on.test_request_context('/'):
        token = anoobis.pass_token()
    client.set_cookie(anoobis.COOKIE, token, domain=on.config['SERVER_NAME'])
    assert client.get('/communities', headers={'User-Agent': DESKTOP}).status_code == 200
    user = make_user(make_instance('test.piefed.local'), 'reader', local=True)
    db.session.commit()
    forget_login()
    member = on.test_client()
    with member.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    assert member.get('/communities').status_code == 200
    # A POST is never challenged: it reaches the router, which answers this GET-only page's 405.
    with patch('app.anoobis.decision', side_effect=AssertionError('asked')) as decided:
        response = on.test_client().post('/communities', headers={'User-Agent': DESKTOP})
    assert response.status_code == 405
    assert decided.call_args is None


def test_off_nothing_is_challenged(on, monkeypatch):  # noqa: F811
    monkeypatch.setitem(on.config, 'ANOOBIS', False)
    assert get(on, '/communities').status_code == 200


def test_htmx_gets_a_whole_page_redirect(on):  # noqa: F811
    response = get(on, '/communities_menu', **{'HX-Request': 'true'})
    assert response.status_code == 204 and response.headers['HX-Redirect'].startswith('/anoobis?next=')


def test_the_tarpit(on, monkeypatch):  # noqa: F811
    monkeypatch.setitem(on.config, 'ANOOBIS_TARPIT_URL', '/maze/')
    with patch('app.anoobis.decision', return_value=anoobis.TARPIT):
        response = get(on, '/communities')
    assert response.status_code == 302 and response.headers['Location'] == '/maze/'


def test_a_decorated_view_is_decided_once(on):  # noqa: F811
    with patch('app.anoobis.decision', wraps=anoobis.decision) as decided:
        get(on, '/modlog')
    assert decided.call_count == 1


@pytest.mark.parametrize('outcome, location', [(anoobis.CHALLENGE, '/anoobis?next=/somewhere'), (anoobis.TARPIT, '/maze/')])
def test_a_decorated_view_still_decides_what_the_gate_leaves(on, monkeypatch, outcome, location):  # noqa: F811
    """A signed-out POST does not pass the gate (GET and HEAD only), so a view's check_anoobis decides it."""
    from app.utils import check_anoobis
    monkeypatch.setitem(on.config, 'ANOOBIS_TARPIT_URL', '/maze/')
    view = check_anoobis(lambda: 'the page')
    with on.test_request_context('/somewhere', method='POST'), patch('app.utils.anoobis_decision', return_value=outcome):
        response = view()
    assert response.status_code == 302 and response.headers['Location'] == location
    with on.test_request_context('/somewhere', method='POST'), \
            patch('app.utils.anoobis_decision', return_value=anoobis.PAGE):
        assert view() == 'the page'


RELAY_AGENTS = ['ActivityRelay/2.0.3 (+https://relay.example)', 'Aode Relay v0.3.115', 'BuzzRelay',
                'pub-relay', 'http.rb/5.1.1 (Mastodon/4.3.0; +https://mastodon.example/)']
AP_ACCEPTS = ['application/activity+json', 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"']


def federation_urls(app):
    """A URL for every GET route that a relay or another server reads: the federation blueprint, the site actor and its
    outbox, and the pages that answer ActivityPub with a document."""
    from app.login_gate import AP_DOCUMENTS, FEDERATION, FEDERATION_BLUEPRINT
    urls = []
    for rule in app.url_map.iter_rules():
        if 'GET' not in rule.methods or not (rule.endpoint.split('.')[0] == FEDERATION_BLUEPRINT
                                             or rule.endpoint in FEDERATION or rule.endpoint in AP_DOCUMENTS):
            continue
        values = {}
        for name, converter in rule._converters.items():
            kind = type(converter).__name__
            values[name] = 1 if kind == 'IntegerConverter' else \
                converter.regex.removeprefix('(?:').removesuffix(')').split('|')[0] if kind == 'AnyConverter' \
                else 'x'
        urls.append(rule.build(values, append_unknown=False)[1])
    return urls


@pytest.mark.parametrize('accept', AP_ACCEPTS)
@pytest.mark.parametrize('agent', RELAY_AGENTS)
def test_a_relay_never_meets_the_challenge_or_the_tarpit(on, agent, accept):  # noqa: F811
    urls = federation_urls(on)
    assert '/actor' in urls and '/.well-known/webfinger' in urls and any(url.startswith('/nodeinfo') for url in urls)
    for url in urls:
        with on.test_request_context(url, headers={'User-Agent': agent, 'Accept': accept}):
            assert anoobis_gate._exempt(), url


def test_a_relays_inbox_post_is_never_decided(on):  # noqa: F811
    with patch('app.anoobis.decision', side_effect=AssertionError('asked')) as decided:
        response = on.test_client().post('/inbox', data='{}', headers={
            'User-Agent': RELAY_AGENTS[0], 'Content-Type': 'application/activity+json'})
    assert response.status_code != 302
    assert 'location' not in response.headers
    assert decided.call_args is None


def an_open_page(url='/data-deletion', **flags):
    """A CMS page; open to every visitor unless `flags` say otherwise."""
    from app.models import CmsPage
    page = CmsPage(url=url, title='Deleting your data', body='ask us', body_html='<p>ask us</p>',
                   **{'open_to_all': True, **flags})
    db.session.add(page)
    db.session.commit()
    return page


class TestAPageOpenToAll:
    """A CMS page an admin opened to every visitor (CmsPage.open_to_all) is read signed-out with no challenge, as the
    privacy page is; nothing else about the gate changes."""

    @pytest.mark.parametrize('path', ['/data-deletion', '/data-deletion?utm_source=store'])
    def test_it_is_served_without_the_challenge(self, on, path):  # noqa: F811
        an_open_page()
        with patch('app.anoobis.decision', side_effect=AssertionError('asked')):
            response = get(on, path)
        assert response.status_code == 200 and b'ask us' in response.data

    def test_a_head_is_answered_too(self, on):  # noqa: F811
        an_open_page()
        with patch('app.anoobis.decision', side_effect=AssertionError('asked')):
            response = on.test_client().head('/data-deletion', headers={'User-Agent': DESKTOP})
        assert response.status_code == 200

    def test_a_page_without_the_flag_is_challenged(self, on):  # noqa: F811
        an_open_page(open_to_all=False)
        assert challenged(get(on, '/data-deletion'), '/data-deletion')
        assert challenged(on.test_client().head('/data-deletion', headers={'User-Agent': DESKTOP}), '/data-deletion')

    def test_members_only_prevails(self, on):  # noqa: F811
        an_open_page(members_only=True)
        assert challenged(get(on, '/data-deletion'), '/data-deletion')
        with on.test_request_context('/data-deletion'):
            assert not anoobis_gate._exempt()

    @pytest.mark.parametrize('path', ['/data-deletion/', '/data-deletion/more', '/data-deletion.html', '/Data-Deletion',
                                      '/other'])
    def test_only_its_exact_path_is_open(self, on, path):  # noqa: F811
        """The 404 handler serves a page at exactly its URL; any other path is another page, or none."""
        an_open_page()
        assert challenged(get(on, path), path)

    def test_a_routed_path_is_not_opened_by_a_page_of_the_same_url(self, on):  # noqa: F811
        """A route answers before the 404 handler, so a CMS page at a routed path is never what is served."""
        an_open_page(url='/communities')
        assert challenged(get(on, '/communities'), '/communities')

    def test_an_ancient_browser_still_goes_to_the_tarpit(self, on, monkeypatch):  # noqa: F811
        monkeypatch.setitem(on.config, 'ANOOBIS_TARPIT_URL', '/maze/')
        an_open_page()
        with patch('app.anoobis.ancient_elsewhere', return_value=True):
            response = get(on, '/data-deletion')
        assert response.status_code == 302 and response.headers['Location'] == '/maze/'
