"""Support for the theme customizer, a separate site that edits token sets: the setting that names it, its OAuth scopes,
the links to it, the token set API, and the signed preview page it frames.
"""
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup

from app import db
from app.oauth_scopes import covers, parse_scope
from app.tokens.customizer import customize_link, customizer_origin, origin_of
from app.utils import set_setting
from tests import test_token_sets
from tests.test_profile_customization import signed_in

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session):
    return test_token_sets.world.__wrapped__(app, db_session)


def page(response):
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser')


class TestTheSetting:
    """The customizer's address, checked when saved and again when read."""

    @pytest.mark.parametrize('value, origin', [
        ('https://customizer.example', 'https://customizer.example'),
        ('https://Customizer.Example/', 'https://customizer.example'),
        ('https://customizer.example:8443', 'https://customizer.example:8443'),
        ('http://customizer.example', None), ('https://customizer.example/app', None),
        ('https://customizer.example/?x=1', None), ('https://customizer.example/#x', None),
        ('https://u:p@customizer.example', None), ('https://', None), ('https://customizer.example:99999', None),
        ("https://a.example 'unsafe-inline'", None), ('https://a.example;b', None), ('https://bü.example', None),
        ('', None), (None, None), (3, None), ('javascript:alert(1)', None),
    ])
    def test_only_an_https_origin(self, value, origin):
        assert origin_of(value) == origin

    def test_read_back_checked_and_the_link(self, app, world):
        with app.test_request_context('/'):
            assert customizer_origin() is None and customize_link('community', 3) is None
            set_setting('customizer_url', 'https://customizer.example')
            link = customize_link('community', 3)
            assert link.startswith('https://customizer.example/?site=') and link.endswith('&kind=community&owner=3')
            set_setting('customizer_url', 'http://stored.otherwise.example')
            assert customize_link('community', 3) is None


class TestTheScopes:
    """The OAuth scopes a customizer asks for."""

    def test_tokens_stand_apart_from_read_and_write(self):
        assert parse_scope('tokens') == 'tokens' and parse_scope('tokens:read tokens:write')
        assert covers('tokens', 'tokens:read') and covers('tokens', 'tokens:write')
        assert not covers('read write follow', 'tokens:read') and not covers('read write', 'tokens:write')
        assert not covers('tokens:read', 'tokens:write')

    def test_the_consent_page_describes_them(self):
        from app.oauth_server.routes import SCOPE_LABELS
        assert {'tokens', 'tokens:read', 'tokens:write'} <= set(SCOPE_LABELS)


def test_the_links_show_only_with_a_customizer(app, world):
    from tests.test_modern_ui import configure
    configure(default_ui='modern')
    client, _token = signed_in(app, world['mod'])
    cid = world['community'].id
    for url in (f'/community/{cid}/appearance', f'/community/{cid}/appearance/theme'):
        assert page(client.get(url)).find(id='customize-link') is None
    set_setting('customizer_url', 'https://customizer.example')
    for url in (f'/community/{cid}/appearance', f'/community/{cid}/appearance/theme'):
        assert page(client.get(url)).find(id='customize-link')['href'].startswith('https://customizer.example/?site=')


def bearer(app, user, scope='tokens'):
    from app.oauth_server import tokens
    with app.test_request_context('/'):
        registered, _secret = tokens.register_app('Customizer', ['urn:ietf:wg:oauth:2.0:oob'], scope, None)
        access, _refresh = tokens.issue_token(registered, user, scope)
    return {'Authorization': f'Bearer {access}'}


def api(app, method, path, user, scope='tokens', **kwargs):
    from tests.conftest import forget_login
    forget_login()
    return getattr(app.test_client(), method)(f'/api/tokens/v1{path}', headers=bearer(app, user, scope), **kwargs)


class TestTheAPI:
    """The token set API: who may use it, and a set's life from draft to removal."""

    def test_the_owners_a_person_may_edit(self, app, world):
        owners = api(app, 'get', '/owners', world['mod']).get_json()
        assert [(owner['kind'], owner['owner']) for owner in owners] == [
            ('profile', world['mod'].id), ('user', world['mod'].id), ('community', world['community'].id)]
        admin = db.session.get(type(world['mod']), 1)
        kinds = [owner['kind'] for owner in api(app, 'get', '/owners', admin).get_json()]
        assert kinds[-1] == 'domain'

    def test_scopes(self, app, world):
        path = f"/sets/community/{world['community'].id}"
        assert api(app, 'get', path, world['mod'], scope='read write').status_code == 403
        assert api(app, 'get', path, world['mod'], scope='tokens:read').status_code == 200
        assert api(app, 'put', path + '/draft', world['mod'], scope='tokens:read', json={}).status_code == 403
        assert app.test_client().get(f'/api/tokens/v1{path}').status_code == 401

    def test_others_sets_are_not_found(self, app, world):
        member = world['member']
        for path in (f"/sets/community/{world['community'].id}", f"/sets/user/{world['mod'].id}", '/sets/team/1',
                     '/sets/community/99999999999', '/sets/domain/1'):
            assert api(app, 'get', path, member).status_code == 404, path

    def test_draft_check_publish_rollback_remove(self, app, world):
        from tests.test_modern_ui_tokens import default_data
        from tests.test_token_sets import failing_contrast
        mod, path = world['mod'], f"/sets/community/{world['community'].id}"
        empty = api(app, 'get', path, mod).get_json()
        assert empty['published'] is None and empty['draft'] is None and empty['history'] == []
        saved = api(app, 'put', path + '/draft', mod, json=failing_contrast())
        assert saved.status_code == 200 and saved.get_json()['draft'] and saved.get_json()['draft_updated_at']
        assert api(app, 'put', path + '/draft', mod, json={'colour': 1}).get_json() == {
            'failures': ['colour: unknown group']}
        checked = api(app, 'post', path + '/check', mod, json=failing_contrast()).get_json()['failures']
        assert checked and all('needs 4.5:1' in failure for failure in checked)
        assert api(app, 'post', path + '/check', mod, json=default_data()).get_json() == {'failures': []}
        refused = api(app, 'post', path + '/publish', mod)
        assert refused.status_code == 422 and refused.get_json()['failures'] == checked
        assert api(app, 'post', path + '/publish', mod, json=default_data()).get_json()['version'] == 1
        published = api(app, 'post', path + '/publish', mod, json={}).get_json()
        assert published['version'] == 2 and [kept['version'] for kept in published['history']] == [2, 1]
        restored = api(app, 'post', path + '/rollback', mod, json={'version': 1}).get_json()
        assert restored['version'] == 3 and restored['published'] == default_data()
        for bad in ({'version': 'one'}, {'version': True}, {'version': 0}, [], {'version': 2 ** 40}):
            assert api(app, 'post', path + '/rollback', mod, json=bad).get_json() == {
                'failures': ['version must be a version number']}
        assert api(app, 'post', path + '/rollback', mod, json={'version': 77}).get_json() == {
            'failures': ['there is no such version']}
        assert api(app, 'delete', path + '/draft', mod).get_json()['draft'] is None
        assert api(app, 'delete', path, mod).get_json()['published'] is None

    def test_bodies_that_are_not_sets(self, app, world):
        mod, path = world['mod'], f"/sets/user/{world['mod'].id}"
        from app.tokens.validate import MAX_BYTES
        assert api(app, 'put', path + '/draft', mod, data=b'{').get_json() == {'failures': ['not JSON']}
        big = api(app, 'put', path + '/draft', mod, data=b' ' * (MAX_BYTES + 1))
        assert big.status_code == 422 and big.get_json()['failures'][0].startswith('a token set is at most')
        assert api(app, 'post', path + '/check', mod, data=b'[').status_code == 422
        assert api(app, 'post', path + '/publish', mod, data=b'nope').status_code == 422
        assert api(app, 'post', path + '/rollback', mod, data=b'nope').status_code == 422
        assert api(app, 'put', path + '/draft', mod).get_json() == {'failures': ['the set must be a JSON object']}


def previewed(app, world, kind='community', owner=None, data=None):
    """A draft for the owner, a customizer set, and the API's preview link (path only)."""
    from urllib.parse import urlsplit
    from tests.test_modern_ui import configure
    configure(default_ui='classic')   # a preview is modern whatever the domain's default
    set_setting('customizer_url', 'https://customizer.example')
    owner = owner or world['community'].id
    data = data if data is not None else {'density': {'$type': 'number', '$value': 1.1}}
    assert api(app, 'put', f'/sets/{kind}/{owner}/draft', world['mod'], json=data).status_code == 200
    answer = api(app, 'post', f'/sets/{kind}/{owner}/preview', world['mod']).get_json()
    assert answer['expires_at'].endswith('Z')
    return urlsplit(answer['url']).path


class TestThePreview:
    """The signed preview page, its stylesheets and its live patches."""

    def test_the_owners_page_with_the_draft_for_nobody(self, app, world):
        path = previewed(app, world)
        client = app.test_client()
        client.set_cookie('session', 'whatever-a-visitor-had')
        client.set_cookie('ui', 'classic')
        response = client.get(path)
        assert response.status_code == 200
        headers = response.headers
        assert headers['Content-Security-Policy'].startswith("script-src 'self' 'nonce-")
        assert headers['Content-Security-Policy'].endswith('; frame-ancestors https://customizer.example')
        assert 'X-Frame-Options' not in headers and 'Set-Cookie' not in headers
        assert headers['Referrer-Policy'] == 'no-referrer' and headers['X-Robots-Tag'] == 'noindex'
        assert headers['Cache-Control'] == 'no-store'
        soup = page(response)
        assert soup.find('html')['class'] == ['m-ui']   # modern, whatever the cookie said
        layer = soup.find('link', id='m-token-preview')
        assert layer['href'] == path + '/draft.css'
        bridge = soup.find('script', id='m-token-bridge')
        assert bridge['data-origin'] == 'https://customizer.example' and bridge['data-axe'].endswith('axe.min.js')
        assert soup.find('body')['data-token-role'] == 'surface text'
        assert world['community'].title in soup.get_text()
        css = client.get(path + '/draft.css')
        assert css.mimetype == 'text/css' and '1.1' in css.get_data(as_text=True)
        assert css.headers['Cache-Control'] == 'no-store'

    def test_no_customizer_no_draft_no_preview(self, app, world):
        cid = world['community'].id
        assert api(app, 'post', f'/sets/community/{cid}/preview', world['mod']).get_json() == {
            'failures': ['no customizer is set on this site']}
        set_setting('customizer_url', 'https://customizer.example')
        assert api(app, 'post', f'/sets/community/{cid}/preview', world['mod']).get_json() == {
            'failures': ['there is no draft to preview']}

    def test_a_signature_that_no_longer_holds_is_not_found(self, app, world):
        path = previewed(app, world)
        client = app.test_client()
        assert client.get(path + 'x').status_code == 404
        assert client.get('/tokens/preview/' + 'a' * 1100).status_code == 404
        # a newer draft retires the link's page; its stylesheet and live patches follow the current draft, as a
        # customizer saves drafts while the framed page stays open
        api(app, 'put', f"/sets/community/{world['community'].id}/draft", world['mod'], json={})
        assert client.get(path).status_code == 404
        assert client.get(path + '/draft.css').status_code == 200 and client.post(path + '/compile', json={}).status_code == 200
        api(app, 'delete', f"/sets/community/{world['community'].id}/draft", world['mod'])
        assert client.get(path + '/draft.css').status_code == 404   # no draft at all: nothing
        path = previewed(app, world)
        set_setting('customizer_url', '')
        assert client.get(path).status_code == 404
        set_setting('customizer_url', 'https://customizer.example')
        with patch('app.tokens.preview.LIFETIME', -1):
            assert client.get(path).status_code == 404

    def test_claims_are_checked_whole(self, app, world):
        from app.tokens.preview import _serializer, grant_for
        path = previewed(app, world)
        with app.test_request_context('/'):
            row = test_token_sets.sets.row_of('community', world['community'].id)
            stamp = row.draft_updated_at.isoformat()
            for claims in ('a string', {'s': row.id, 'k': 'community', 'o': row.owner_id, 'd': stamp, 'h': 999},
                           {'s': 'x', 'k': 'community', 'o': row.owner_id, 'd': stamp, 'h': 1},
                           {'s': row.id, 'k': 'profile', 'o': row.owner_id, 'd': stamp, 'h': 1}):
                assert grant_for(_serializer().dumps(claims)) is None
            assert grant_for(None) is None
            assert grant_for(path.rsplit('/', 1)[1]) is row

    def test_a_post_of_the_community_and_nothing_else(self, app, world):
        from tests.factories import make_post
        post = make_post(world['community'], world['mod'], 'https://test.piefed.local/post/prev1', title='Glue-up')
        elsewhere = make_post(world['remote'], world['mod'], 'https://remote.example/post/prev2', title='Away')
        db.session.commit()
        path = previewed(app, world)
        client = app.test_client()
        shown = client.get(f'{path}?post={post.id}')
        assert shown.status_code == 200 and 'Glue-up' in shown.get_data(as_text=True)
        for other in (str(elsewhere.id), 'x', '99999999999', '999999'):
            assert client.get(f'{path}?post={other}').status_code == 404

    def test_a_page_nobody_may_see_previews_as_nothing(self, app, world):
        path = previewed(app, world)
        world['community'].private = True
        db.session.commit()
        response = app.test_client().get(path)
        assert response.status_code == 404

    def test_a_profile_and_a_persons_own_and_the_domains(self, app, world):
        mod = world['mod']
        client = app.test_client()
        soup = page(client.get(previewed(app, world, 'profile', mod.id)))
        assert soup.find('link', id='m-token-preview') and mod.user_name in soup.get_text()
        own = page(client.get(previewed(app, world, 'user', mod.id)))
        links = [link['href'] for link in own.find_all('link', rel='stylesheet') if '/tokens/' in link['href']]
        assert links[-1].endswith('/draft.css')   # the person's own layer, over the page
        admin = db.session.get(type(mod), 1)
        world['mod'] = admin
        domain = page(client.get(previewed(app, world, 'domain', 1)))
        links = [link['href'] for link in domain.find_all('link', rel='stylesheet') if '/tokens/' in link['href']]
        assert links == [links[0]] and links[0].endswith('/draft.css')

    def test_the_owner_gone_previews_nothing(self, app, world):
        from app.tokens.preview import _target
        from app.tables.themes import TokenSet
        with app.test_request_context('/'):
            assert _target(TokenSet(owner_kind='community', owner_id=987654)) is None
            assert _target(TokenSet(owner_kind='profile', owner_id=987654)) is None

    def test_a_draft_no_longer_valid_compiles_empty(self, app, world):
        path = previewed(app, world)
        row = test_token_sets.sets.row_of('community', world['community'].id)
        row.draft = {'colour': 1}
        db.session.commit()
        assert app.test_client().get(path + '/draft.css').get_data(as_text=True) == '@layer tokens.context {}\n'

    def test_live_patches_compile_by_signature_alone(self, app, world):
        path = previewed(app, world)
        client = app.test_client()
        answer = client.post(path + '/compile', json={'shape': {'radius': {'$type': 'dimension',
                                                                          '$value': {'value': 4, 'unit': 'px'}}}})
        assert answer.status_code == 200 and answer.mimetype == 'text/css' and '4px' in answer.get_data(as_text=True)
        assert answer.headers['Cache-Control'] == 'no-store'
        refused = client.post(path + '/compile', json={'colour': 1})
        assert refused.status_code == 422 and refused.get_json() == {'failures': ['colour: unknown group']}
        assert client.post(path + '/compile', data=b'{').status_code == 422
        assert client.post('/tokens/preview/nope/compile', json={}).status_code == 404

    def test_the_bridge_is_on_previews_only(self, app, world):
        from app.tokens.preview import bridge
        from tests.test_modern_ui import configure
        configure(default_ui='modern')
        assert page(app.test_client().get(f"/c/{world['community'].name}")).find(id='m-token-bridge') is None
        with app.app_context():
            assert bridge() is None

    def test_the_wsgi_wrapper_leaves_other_paths_alone(self, app):
        from app.tokens.preview import DropPreviewCookies
        seen = []

        def inner(environ, start_response):
            seen.append(environ.get('HTTP_COOKIE'))
            start_response('200 OK', [('Set-Cookie', 'a=b'), ('X-Kept', '1')])
            return [b'']
        headers = []
        wrapped = DropPreviewCookies(inner)
        wrapped({'PATH_INFO': '/c/x', 'HTTP_COOKIE': 'session=1'}, lambda status, h, exc=None: headers.append(h))
        wrapped({'PATH_INFO': '/tokens/preview/abc', 'HTTP_COOKIE': 'session=1'},
                lambda status, h, exc=None: headers.append(h))
        assert seen == ['session=1', None]
        assert headers == [[('Set-Cookie', 'a=b'), ('X-Kept', '1')], [('X-Kept', '1')]]



class TestSecurityReviewP6:
    """Limits on the preview's framing and policy, and on what counts as a customizer address."""

    def test_the_pages_own_policy_is_kept(self):
        from app.request_hooks import ONION_POLICY
        from app.tokens.preview import framed_policy
        onion = ONION_POLICY.format(nonce='n1')
        assert framed_policy(onion, 'n1', 'https://c.example') == onion.rstrip('; ') + '; frame-ancestors https://c.example'
        assert framed_policy(None, 'n2', 'https://c.example').startswith("script-src 'self' 'nonce-n2'")

    @pytest.mark.parametrize('kind', ['community', 'user'])
    def test_the_bot_challenge_does_not_take_the_previews_own_page(self, app, world, monkeypatch, kind):
        """The preview renders its owner's page in a nested request with nobody signed in. The bot challenge guards
        signed-out pages, so it must let that request through, or the customizer's frame shows nothing.
        """
        monkeypatch.setitem(app.config, 'ANOOBIS', True)
        owner = world['mod'].id if kind == 'user' else None
        path = previewed(app, world, kind=kind, owner=owner)
        response = app.test_client().get(path)
        assert response.status_code == 200 and 'X-Frame-Options' not in response.headers
        assert response.headers['Content-Security-Policy'].endswith('; frame-ancestors https://customizer.example')
        challenged = app.test_client().get('/')   # the gate is on: the same page, asked for outside a preview
        assert challenged.status_code == 302 and '/anoobis' in challenged.headers['Location']

    def test_only_a_shown_preview_may_be_framed(self, app, world):
        path = previewed(app, world)
        client = app.test_client()
        assert 'X-Frame-Options' not in client.get(path).headers
        for other in (path + 'x', '/tokens/preview/x/foo', path + '?post=nope'):
            assert client.get(other).headers.get('X-Frame-Options') == 'DENY', other

    def test_a_post_number_in_other_digits_is_no_post(self, app, world):
        path = previewed(app, world)
        assert app.test_client().get(f'{path}?post=²').status_code == 404

    @pytest.mark.parametrize('value, origin', [
        ('https://*', None), ('https://*.example', None), ('https://a$b.example', None), ('https://a_b.example', None),
        ('https://-a.example', None), ('https://x.example:443', 'https://x.example'),
        ('https://x.example:8443', 'https://x.example:8443'), ('https://' + 'a' * 64 + '.example', None),
    ])
    def test_the_customizer_is_a_host_name(self, value, origin):
        assert origin_of(value) == origin

    def test_the_tokens_label_names_the_sites_theme(self):
        from app.oauth_server.routes import SCOPE_LABELS
        assert "the site's" in str(SCOPE_LABELS['tokens'])


class TestPreviewsOnAPrivateInstance:
    """A signed preview passes the login gate, as nobody, for its owner's page only."""

    def make_private(self):
        from app.models import Site
        from tests.test_modern_ui import configure
        db.session.get(Site, 1).private_instance = True
        db.session.commit()
        configure(private_instance=True)

    def test_the_page_and_the_domains_layer_by_signature(self, app, world):
        with app.test_request_context('/'):
            from app.tokens import store
            store('domain', 1, {'density': {'$type': 'number', '$value': 0.9}})
            db.session.commit()
        path = previewed(app, world)
        self.make_private()
        client = app.test_client()
        assert client.get(f"/c/{world['community'].name}").status_code == 302   # the gate, for anyone else
        response = client.get(path)
        assert response.status_code == 200
        links = [link['href'] for link in page(response).find_all('link', rel='stylesheet') if '/tokens/' in link['href']]
        assert links == [path + '/domain.css', path + '/draft.css']
        domain = client.get(path + '/domain.css')
        assert domain.status_code == 200 and '0.9' in domain.get_data(as_text=True)
        assert client.post(path + '/compile', json={}).status_code == 200

    def test_the_domains_layer_only_when_there_is_one_and_not_for_its_own_preview(self, app, world):
        path = previewed(app, world)
        client = app.test_client()
        assert client.get(path + '/domain.css').status_code == 404   # no domain set
        assert client.get('/tokens/preview/nope/domain.css').status_code == 404
        admin = db.session.get(type(world['mod']), 1)
        world['mod'] = admin
        own = previewed(app, world, 'domain', 1)
        assert client.get(own + '/domain.css').status_code == 404

    def test_nothing_else_passes_the_gate_by_the_environ(self, app, world):
        from app.login_gate import _previewing
        with app.test_request_context('/', headers={'pyfedi.token_preview': '1'}):
            assert not _previewing()


class TestPrivatePreviewsAreSingleUse:
    """On a site that requires login, a preview link renders its page once."""

    def test_a_second_render_is_refused(self, app, world):
        path = previewed(app, world)
        TestPreviewsOnAPrivateInstance().make_private()
        client = app.test_client()
        assert client.get(path).status_code == 200
        assert client.get(path).status_code == 404
        assert client.get(path + '/draft.css').status_code == 200   # its stylesheets stay usable for the bridge

    def test_without_redis_it_is_refused(self, app, world, monkeypatch):
        import app as app_package
        path = previewed(app, world)
        TestPreviewsOnAPrivateInstance().make_private()
        monkeypatch.setattr(app_package, 'redis_client', None)
        assert app.test_client().get(path).status_code == 404

    def test_a_public_site_lets_the_customizer_reload_it(self, app, world):
        path = previewed(app, world)
        client = app.test_client()
        assert client.get(path).status_code == 200 and client.get(path).status_code == 200

    def test_a_content_warning_still_stands(self, app, world, monkeypatch):
        path = previewed(app, world)
        TestPreviewsOnAPrivateInstance().make_private()
        monkeypatch.setitem(app.config, 'CONTENT_WARNING', True)
        assert app.test_client().get(path).status_code == 404


class TestTheAutomatedReviewOfP8:
    """The nonce that makes a private preview's link work once."""

    def test_a_use_is_remembered_by_the_signed_nonce(self, app, world):
        """The marker is the signed nonce, so no other spelling of the link renders a private preview again."""
        from app.tokens.preview import _first_use, _grant, _serializer
        path = previewed(app, world)
        signed = path.rsplit('/', 1)[1]
        TestPreviewsOnAPrivateInstance().make_private()
        assert app.test_client().get(path).status_code == 200
        with app.test_request_context('/'):
            _row, nonce = _grant(signed)
            assert _serializer().loads(signed)['n'] == nonce and len(nonce) == 32
            assert _first_use(nonce) is False   # whatever string carried it

    def test_a_signature_without_a_nonce_is_nothing(self, app, world):
        from app.tokens.preview import _serializer, grant_for
        previewed(app, world)
        with app.test_request_context('/'):
            row = test_token_sets.sets.row_of('community', world['community'].id)
            claims = {'s': row.id, 'k': 'community', 'o': row.owner_id, 'd': row.draft_updated_at.isoformat(), 'h': 1}
            assert grant_for(_serializer().dumps(claims)) is None



def test_the_schema_publishes_the_contrast_rules():
    """The customizer's live check must match the server's."""
    from app.tokens.schema import PAIRS, json_schema
    contrast = json_schema()['x-contrast']
    assert contrast['schemes'] == ['light', 'dark'] and 'floored to two decimals' in contrast['algorithm']
    assert [(pair['foreground'], pair['background'], pair['minimum']) for pair in contrast['pairs']] == list(PAIRS)


class TestTheP8Review:
    """Rights that are checked again when they may have changed."""

    def test_a_lapsed_member_reads_and_writes_no_theme(self, app, world, monkeypatch):
        """The token layer refuses a lapsed member already (401); the API checks again itself (403)."""
        from app.models import User
        monkeypatch.setattr(User, 'access_has_lapsed', lambda self: True)
        assert api(app, 'get', f"/sets/user/{world['member'].id}", world['member']).status_code in (401, 403)
        monkeypatch.setattr('app.oauth_server.protect.tokens.usable_token', lambda token: True)
        assert api(app, 'get', f"/sets/user/{world['member'].id}", world['member']).status_code == 403
        assert api(app, 'post', f"/sets/user/{world['member'].id}/preview", world['member']).status_code == 403

    def test_a_newer_draft_only_while_the_signer_may_edit(self, app, world):
        path = previewed(app, world)
        api(app, 'put', f"/sets/community/{world['community'].id}/draft", world['mod'], json={})
        client = app.test_client()
        assert client.get(path + '/draft.css').status_code == 200
        from app.models import CommunityMember
        CommunityMember.query.filter_by(user_id=world['mod'].id).update({'is_moderator': False})
        db.session.commit()
        assert client.get(path + '/draft.css').status_code == 404   # no longer theirs to edit
        with app.test_request_context('/'):
            from app.tokens.preview import _signer_may_edit
            assert not _signer_may_edit(None, None) and not _signer_may_edit(True, None)



def test_the_schema_carries_the_defaults():
    from app.tokens import default_tokens
    from app.tokens.schema import json_schema
    from app.tokens.validate import parse
    defaults = json_schema()['x-defaults']
    assert '$description' not in defaults and parse(defaults)[0] == default_tokens()
