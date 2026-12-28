"""Modern UI design tokens: the format, validation with WCAG contrast, the compiler, storage, the stylesheet route's
visibility rules, precedence on the page, the CLI, the stylesheets themselves and the migrations.

A token set is untrusted input from whoever owns it: the tests of `parse` and `compile_css` include what an attacker
would send.
"""
import copy
import importlib.util
import json
import re
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import text

from app import db
from app.models import default_config
from app.tables.themes import TokenSet
from app.storefront import clear_domain_cache
from app.tokens import (DEFAULT_CSS_PATH, DEFAULT_PATH, context_allowed, default_css, default_tokens, find, load,
                        store, stylesheet, token_stylesheets)
from app.tokens.compile import compile_css
from app.tokens.schema import FONTS, PAIRS, ROLES, json_schema
from app.tokens.validate import MAX_BYTES, parse, ratio
from tests.conftest import forget_login
from tests.factories import make_community, make_community_member, make_instance, make_user
from tests.test_admin_site_profile import login

pytestmark = pytest.mark.usefixtures('site')

REPO = Path(__file__).resolve().parent.parent


def default_data() -> dict:
    """The shipped token set, fresh for a test to change."""
    with open(DEFAULT_PATH, encoding='utf-8') as handle:
        return json.load(handle)


def colour(hex_value: str) -> dict:
    """A colour token for `#rrggbb`."""
    return {'$type': 'color', '$value': {'colorSpace': 'srgb',
                                         'components': [int(hex_value[i:i + 2], 16) / 255 for i in (1, 3, 5)]}}


def failures_of(data) -> list:
    """What `parse` finds wrong with the set; it must answer tokens or failures, never both."""
    tokens, failures = parse(data)
    assert (tokens is None) == bool(failures)
    return failures


class TestValidation:
    """`parse`: every rule of the format, and the contrast of each pair of colours."""
    def test_the_defaults_pass(self):
        assert failures_of(default_data()) == []
        assert set(default_tokens().colors) == set(ROLES)

    def test_an_empty_set_is_valid_and_sets_nothing(self):
        tokens, failures = parse({})
        assert failures == [] and tokens.colors == {} and tokens.numbers == {}

    @pytest.mark.parametrize('data', [None, [], 'x', 3, True])
    def test_a_set_must_be_an_object(self, data):
        assert failures_of(data) == ['the set must be a JSON object']

    def test_unknown_groups_and_tokens_are_refused(self):
        data = {'colour': {}, 'type': {'size': {'$type': 'number', '$value': 1}}, 'motion': {'more': 1}}
        failures = failures_of(data)
        assert 'colour: unknown group' in failures and 'type.size: unknown token' in failures
        assert 'motion.more: unknown token' in failures

    def test_a_set_with_colours_must_have_every_role_in_both_schemes(self):
        data = default_data()
        del data['color']['link']
        del data['color']['text']['dark']
        failures = failures_of(data)
        assert 'color.link: must have light and dark' in failures
        assert 'color.text: must have light and dark' in failures

    @pytest.mark.parametrize('value, message', [
        ({'colorSpace': 'display-p3', 'components': [0, 0, 0]}, 'colorSpace must be srgb'),
        ({'colorSpace': 'srgb', 'components': [0, 0]}, 'components must be three numbers'),
        ({'colorSpace': 'srgb', 'components': [0, 0, 1.5]}, 'each component must be between 0 and 1'),
        ({'colorSpace': 'srgb', 'components': [0, 0, -0.1]}, 'each component must be between 0 and 1'),
        ({'colorSpace': 'srgb', 'components': [0, 0, True]}, 'each component must be between 0 and 1'),
        ({'colorSpace': 'srgb', 'components': [0, 0, float('nan')]}, 'each component must be between 0 and 1'),
        ({'colorSpace': 'srgb', 'components': [0, 0, 10 ** 400]}, 'each component must be between 0 and 1'),
        ({'colorSpace': 'srgb', 'components': [0, 0, '0']}, 'each component must be between 0 and 1'),
        ({'colorSpace': 'srgb', 'components': [0, 0, 0], 'alpha': 0.5}, 'alpha must be 1'),
        ({'colorSpace': 'srgb', 'components': [0, 0, 0], 'url': 'x'}, 'not a colour'),
        ('#ffffff', 'not a colour'),
    ])
    def test_a_bad_colour_is_named(self, value, message):
        data = default_data()
        data['color']['accent']['light'] = {'$type': 'color', '$value': value}
        assert f'color.accent.light: {message}' in failures_of(data)

    @pytest.mark.parametrize('node, message', [
        ({'$type': 'number', '$value': {}}, '$type must be color'),
        ({'$value': {}}, '$type must be color'),
        ({'$type': 'color'}, 'not a token'),
        ({'$type': 'color', '$value': {}, '$extra': 1}, 'not a token'),
        ('red', 'not a token'),
    ])
    def test_a_bad_token_is_named(self, node, message):
        data = default_data()
        data['color']['accent']['light'] = node
        assert f'color.accent.light: {message}' in failures_of(data)

    def test_the_hex_is_ignored_the_components_decide(self):
        data = default_data()
        data['color']['accent']['light']['$value']['hex'] = '#000000; } body { display: none'
        tokens, failures = parse(data)
        assert failures == [] and tokens.colors['accent']['light'] == (0x34, 0x51, 0xd1)

    @pytest.mark.parametrize('path, node, ok', [
        (('type', 'body'), {'$type': 'fontFamily', '$value': 'fraunces'}, True),
        (('type', 'body'), {'$type': 'fontFamily', '$value': 'Comic Sans'}, False),
        (('type', 'body'), {'$type': 'fontFamily', '$value': ['inter']}, False),
        (('type', 'heading'), {'$type': 'string', '$value': 'inter'}, False),
        (('type', 'scale'), {'$type': 'number', '$value': 1.25}, True),
        (('type', 'scale'), {'$type': 'number', '$value': 1.26}, False),
        (('type', 'scale'), {'$type': 'number', '$value': True}, False),
        (('type', 'line-height'), {'$type': 'number', '$value': 1.3}, True),
        (('type', 'line-height'), {'$type': 'number', '$value': 'tall'}, False),
        (('density',), {'$type': 'number', '$value': 0.85}, True),
        (('density',), {'$type': 'number', '$value': 0.5}, False),
        (('shape', 'radius'), {'$type': 'dimension', '$value': {'value': 24, 'unit': 'px'}}, True),
        (('shape', 'radius'), {'$type': 'dimension', '$value': {'value': 24, 'unit': 'em'}}, False),
        (('shape', 'radius'), {'$type': 'dimension', '$value': {'value': 25, 'unit': 'px'}}, False),
        (('shape', 'radius'), {'$type': 'dimension', '$value': 12}, False),
        (('shape', 'border'), {'$type': 'dimension', '$value': {'value': 1, 'unit': 'px', 'x': 1}}, False),
        (('motion', 'reduce'), {'$type': 'number', '$value': 1}, True),
        (('motion', 'reduce'), {'$type': 'number', '$value': 0.5}, False),
        (('motion', 'reduce'), {'$type': 'number', '$value': False}, False),
        (('density',), {'$type': 'dimension', '$value': {'value': 1, 'unit': 'px'}}, False),
        (('shape', 'radius'), {'$type': 'number', '$value': 8}, False),
        (('motion', 'reduce'), {'$type': 'color', '$value': 1}, False),
    ])
    def test_each_bound(self, path, node, ok):
        data = {}
        target = data
        for key in path[:-1]:
            target = target.setdefault(key, {})
        target[path[-1]] = node
        assert (failures_of(data) == []) is ok

    @pytest.mark.parametrize('group', ['color', 'type', 'shape', 'motion'])
    def test_a_group_must_be_an_object(self, group):
        assert f'{group}: must be a group' in failures_of({group: 'x'})

    @pytest.mark.parametrize('foreground, background, minimum', PAIRS)
    def test_every_pair_is_checked_in_both_schemes(self, foreground, background, minimum):
        for scheme in ('light', 'dark'):
            data = default_data()
            data['color'][foreground][scheme] = copy.deepcopy(data['color'][background][scheme])
            failures = failures_of(data)
            assert any(f.startswith(f'{scheme}: {foreground} on {background} is 1.00:1') for f in failures), failures

    def test_a_failure_never_rounds_up_to_a_pass(self):
        # #777777 on white is 4.48:1: under 4.5, reported as 4.47 or 4.48, never 4.50
        data = default_data()
        data['color']['text-muted']['light'] = colour('#777777')
        data['color']['surface-raised']['light'] = colour('#ffffff')
        failure = next(f for f in failures_of(data) if 'text-muted on surface-raised' in f)
        assert re.search(r'is 4\.4\d:1', failure)

    def test_the_ratio(self):
        assert round(ratio((0, 0, 0), (255, 255, 255)), 2) == 21.0
        assert ratio((10, 10, 10), (10, 10, 10)) == 1.0

    def test_broken_shipped_defaults_never_serve(self, monkeypatch, tmp_path):
        import app.tokens as tokens
        broken = tmp_path / 'default.tokens.json'
        broken.write_text('{"colour": {}}')
        monkeypatch.setattr(tokens, 'DEFAULT_PATH', str(broken))
        tokens.default_tokens.cache_clear()
        try:
            with pytest.raises(ValueError, match='colour: unknown group'):
                tokens.default_tokens()
        finally:
            tokens.default_tokens.cache_clear()

    def test_an_unknown_owner_kind_is_never_visible(self, app):
        from app.tokens.access import owner_visible
        with app.test_request_context():
            assert owner_visible('team', 1) is False

    def test_the_json_schema_names_every_rule(self):
        schema = json_schema()
        assert set(schema['properties']['color']['required']) == set(ROLES)
        family = schema['properties']['type']['properties']['body']['properties']['$value']['anyOf']
        assert family[0]['enum'] == sorted(FONTS) and family[1]['pattern'] == '^asset:[0-9]{1,12}$'
        assert schema['additionalProperties'] is False


# nothing an author wrote may reach the CSS

HOSTILE = ['red; } body { display: none } :root {', '</style><script>alert(1)</script>', 'url(https://evil.example/x)',
           'expression(alert(1))', '\\3c /style\\3e', '@import "x";', '"evil"', "'evil'", 'nul\x00byte']


class TestCompiling:
    """`compile_css`: only values it formats itself reach the stylesheet."""
    def test_the_default_stylesheet_is_generated_from_the_json(self):
        assert Path(DEFAULT_CSS_PATH).read_text(encoding='utf-8') == default_css()

    def test_layers_and_schemes(self):
        css = compile_css(default_tokens(), 'domain')
        assert css.startswith('@layer tokens.domain {')
        assert '--m-color-text: #1b1c1f;' in css and '--m-color-text: #ecedef;' in css
        assert ':root:not([data-scheme="light"])' in css and ':root[data-scheme="dark"]' in css
        assert "--m-font-heading: 'Source Serif 4', Georgia, serif;" in css
        assert '--m-radius: 16px;' in css and '--m-motion: 1;' in css

    def test_a_set_without_colours_has_no_dark_block(self):
        tokens, _ = parse({'motion': {'reduce': {'$type': 'number', '$value': 1}}, 'density': {'$type': 'number',
                                                                                             '$value': 0.9}})
        css = compile_css(tokens, 'user')
        assert 'prefers-color-scheme' not in css and '--m-motion: 0;' in css and '--m-density: 0.9;' in css

    def test_an_unknown_layer_is_refused(self):
        with pytest.raises(ValueError):
            compile_css(default_tokens(), 'viewer')

    @pytest.mark.parametrize('hostile', HOSTILE)
    def test_hostile_strings_never_reach_the_stylesheet(self, hostile):
        data = default_data()
        data['color']['accent']['light']['$value']['hex'] = hostile
        data['$description'] = hostile
        data['type'] = {'body': {'$type': 'fontFamily', '$value': 'inter', '$description': hostile}}
        tokens, failures = parse(data)
        assert failures == []
        css = compile_css(tokens, 'context')
        assert hostile not in css
        allowed = re.compile(r"^(@layer tokens\.context \{|  :root \{|\s+--m-[a-z0-9-]+: [#a-zA-Z0-9.',\- ]+;|\s+\}|\}|"
                             r'  @media \(prefers-color-scheme: dark\) \{|    :root:not\(\[data-scheme="light"\]\) \{|'
                             r'  :root\[data-scheme="dark"\] \{)$')
        assert all(allowed.match(line) for line in css.splitlines()), [bad for bad in css.splitlines() if not allowed.match(bad)]

    @pytest.mark.parametrize('hostile', HOSTILE)
    def test_a_hostile_font_name_is_refused(self, hostile):
        assert failures_of({'type': {'body': {'$type': 'fontFamily', '$value': hostile}}})

    def test_numbers_are_formatted_by_the_compiler(self):
        tokens, _ = parse({'type': {'scale': {'$type': 'number', '$value': 1.0000001}}})
        assert '--m-type-scale: 1;' in compile_css(tokens, 'user')


class TestStoring:
    """Loading a stored set and saving a new version of one."""
    def test_load_refuses_what_is_not_a_valid_set(self):
        assert load(b'{') == (None, ['not JSON'])
        assert load(b' ' * (MAX_BYTES + 1))[1][0].startswith('a token set is at most')
        assert load(b'[' * 100000 + b']' * 100000)[0] is None
        data, failures = load(json.dumps(default_data()))
        assert failures == [] and data == default_data()
        assert load(b'{"colour": 1}') == (None, ['colour: unknown group'])

    def test_store_validates_versions_and_finds(self, app, db_session):
        with app.test_request_context():
            assert store('team', 1, {}) == ["unknown owner kind 'team'"]
            assert store('domain', 1, {'colour': 1}) == ['colour: unknown group']
            assert db.session.query(TokenSet).count() == 0
            assert store('domain', 1, default_data()) == []
            db.session.commit()
            assert find('domain', 1).version == 1
            assert store('domain', 1, {}) == []
            db.session.commit()
            assert find('domain', 1).version == 2 and find('domain', 1).published == {}
        assert find('domain', 1).version == 2   # outside a request: no memo, still found
        assert find('nonsense', 1) is None and find('domain', '1') is None and find('domain', True) is None

    def test_a_stored_set_that_no_longer_validates_serves_empty(self, app, db_session):
        row = TokenSet(owner_kind='community', owner_id=5, published={'colour': 1}, version=1)
        assert stylesheet(row) == '/* this token set no longer validates */\n@layer tokens.context {}\n'


@pytest.fixture
def world(app, db_session):
    """A domain, communities and people with token sets, some of them hidden from an outsider."""
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'founder', local=True)
    member = make_user(instance, 'member', local=True)
    outsider = make_user(instance, 'outsider', local=True)
    for user in (member, outsider):
        user.verified = True
    public = make_community('woodworking')
    public.ap_id, public.instance_id = None, 1
    secret = make_community('secret')
    secret.ap_id, secret.instance_id, secret.private = None, 1, True
    remote = make_community('elsewhere', host='remote.example')
    remote.ap_id = 'https://remote.example/c/elsewhere'
    db.session.commit()
    make_community_member(member, secret)
    for kind, owner in (('domain', 1), ('community', public.id), ('community', secret.id), ('community', remote.id),
                        ('profile', member.id), ('user', member.id), ('user', outsider.id)):
        assert store(kind, owner, {'density': {'$type': 'number', '$value': 1}}) == []
    default_config().default_ui = 'modern'
    db.session.commit()
    clear_domain_cache()
    yield {'member': member, 'outsider': outsider, 'public': public, 'secret': secret, 'remote': remote}
    clear_domain_cache()


def css_get(app, path, user=None):
    """The response for a stylesheet as `user` or a visitor."""
    forget_login()
    client = app.test_client()
    if user is not None:
        login(client, user)
    forget_login()
    return client.get(path)


def address(kind, owner_id):
    """The address a page links a stored set at, or an old one's once the set is gone: the row and its version."""
    row = db.session.query(TokenSet).filter_by(owner_kind=kind, owner_id=owner_id).first()
    return f'/tokens/{kind}/{owner_id}.css?v=' + (f'{row.id}-{row.version}' if row is not None else '1')


class TestTheRoute:
    """`/tokens/<kind>/<id>.css`: caching, and who is told that a set exists."""
    def test_the_current_version_is_cached_for_good(self, app, world):
        domain = css_get(app, address('domain', 1))
        assert domain.headers['Cache-Control'] == 'public, max-age=31536000, immutable'
        response = css_get(app, address('community', world['public'].id))
        assert response.status_code == 200 and response.mimetype == 'text/css'
        # who may see a community's set depends on the reader: never one shared answer
        assert response.headers['Cache-Control'] == 'private, max-age=31536000, immutable'
        # a signed-out answer has the cookie stripped from Vary (app.StripCookieVaryForAnonymous)
        signed_in = css_get(app, address('community', world['public'].id), world['member'])
        assert signed_in.headers['Cache-Control'].startswith('private') and 'Cookie' in signed_in.headers['Vary']
        assert response.headers['X-Content-Type-Options'] == 'nosniff'
        assert response.get_data(as_text=True).startswith('@layer tokens.context {')

    @pytest.mark.parametrize('query', ['', '?v=0', '?v=1', '?v=2', '?v=x'])
    def test_another_version_redirects_to_the_current(self, app, world, query):
        response = css_get(app, f"/tokens/community/{world['public'].id}.css{query}")
        assert response.status_code == 302
        assert response.headers['Location'].endswith(address('community', world['public'].id))

    def test_a_private_communitys_set_is_for_members_only_and_never_shared(self, app, world):
        path = address('community', world['secret'].id)
        assert css_get(app, path).status_code == 404
        assert css_get(app, path, world['outsider']).status_code == 404
        response = css_get(app, path, world['member'])
        assert response.status_code == 200 and response.headers['Cache-Control'].startswith('private')
        assert css_get(app, address('profile', world['member'].id)).headers['Cache-Control'].startswith('private')

    @pytest.mark.parametrize('path', ['/tokens/community/{remote}.css?v=1', '/tokens/community/999999.css?v=1',
                                      '/tokens/domain/2.css?v=1', '/tokens/team/1.css?v=1',
                                      '/tokens/profile/999999.css?v=1'])
    def test_every_refusal_is_the_same_404(self, app, world, path):
        assert css_get(app, path.format(remote=world['remote'].id)).status_code == 404

    def test_a_banned_or_deleted_owner_serves_nothing(self, app, world):
        world['public'].banned = True
        world['member'].deleted = True
        db.session.commit()
        assert css_get(app, address('community', world['public'].id)).status_code == 404
        assert css_get(app, address('profile', world['member'].id)).status_code == 404

    def test_an_owner_without_a_set_is_a_404(self, app, world):
        db.session.query(TokenSet).filter_by(owner_kind='profile').delete()
        db.session.commit()
        assert css_get(app, address('profile', world['member'].id)).status_code == 404

    def test_the_domains_set_and_the_schema(self, app, world):
        assert css_get(app, address('domain', 1)).status_code == 200
        response = css_get(app, '/tokens/schema/v1.json')
        assert response.status_code == 200 and response.get_json()['title'] == 'Modern UI token set'

    def test_the_schema_is_open_on_a_domain_that_requires_login(self, app, world):
        """An editor fetches the schema with no session, so a members-only domain must not send it to the login page."""
        from app.models import Site
        db.session.get(Site, 1).private_instance = True
        db.session.commit()
        clear_domain_cache()
        assert css_get(app, address('domain', 1)).status_code == 302   # the gate is on
        response = css_get(app, '/tokens/schema/v1.json')
        assert response.status_code == 200 and response.get_json()['title'] == 'Modern UI token set'


class TestPrecedence:
    """Which sets a page links, and in what order."""
    def links(self, app, context=None, user=None):
        """The token stylesheets a page with this context links for `user`."""
        with app.test_request_context():
            if user is not None:
                from flask_login import login_user
                login_user(user)
            return token_stylesheets(context)

    def test_a_visitor_sees_the_domain_and_the_context(self, app, world):
        """Signed-out visitors see community and profile themes, as in the classic UI; no user theme."""
        links = self.links(app, ('community', world['public'].id))
        assert links == [address('domain', 1), address('community', world['public'].id)]

    def test_a_member_also_gets_their_own_set_last(self, app, world):
        member = world['member']
        links = self.links(app, ('profile', member.id), member)
        assert links == [address('domain', 1), address('profile', member.id),
                         address('user', member.id)]

    def test_turning_community_themes_off_drops_the_context(self, app, world):
        member = world['member']
        member.allow_community_themes = False
        db.session.commit()
        links = self.links(app, ('community', world['public'].id), member)
        assert links == [address('domain', 1), address('user', member.id)]

    def test_a_context_the_viewer_may_not_see_is_not_linked(self, app, world):
        assert len(self.links(app, ('community', world['secret'].id))) == 1
        assert len(self.links(app, ('community', world['remote'].id))) == 1

    @pytest.mark.parametrize('context', [('domain', 1), ('user', 2), ('community', '1'), ('community',), 'x', None])
    def test_a_context_that_is_not_a_page_owner_is_ignored(self, app, world, context):
        assert self.links(app, context) == [address('domain', 1)]

    def test_context_allowed_asks_the_per_community_choice(self, app, world, monkeypatch):
        member = world['member']
        monkeypatch.setattr(type(member), 'community_theme_allowed', lambda self, community_id: False)
        with app.test_request_context():
            from flask_login import login_user
            login_user(member)
            assert context_allowed('community', world['public'].id) is False
            assert context_allowed('profile', member.id) is True

    def test_the_page_links_them_after_modern_css(self, app, world):
        forget_login()
        soup = BeautifulSoup(app.test_client().get('/keyboard_shortcuts').get_data(as_text=True), 'html.parser')
        hrefs = [link['href'] for link in soup.find_all('link', rel='stylesheet')]
        assert address('domain', 1) in hrefs
        modern = soup.head.find('style', id='m-modern-css')   # modern.css, inline: it fixes the layer order
        assert modern.find_next('link', href=address('domain', 1))


def test_every_rule_in_modern_css_is_in_a_layer():
    """Only the viewer's own unlayered CSS may beat the layers: modern.css's imports all name a layer, and the files it
    imports into no layer wrap themselves in one.
    """
    folder = REPO / 'app' / 'static' / 'css' / 'modern'
    entry = (folder / 'modern.css').read_text()
    body = re.sub(r'/\*.*?\*/', '', entry, flags=re.S)
    statements = [s.strip() for s in body.split(';') if s.strip()]
    assert statements[0].startswith('@layer classic, reset, tokens.default')
    for statement in statements[1:]:
        imported = re.fullmatch(r'@import url\("([^"]+)"\)(?: layer\(([a-z.]+)\))?', statement)
        assert imported, statement
        if imported.group(2) is None:
            wrapped = re.sub(r'/\*.*?\*/', '', (folder / imported.group(1)).read_text(), flags=re.S).strip()
            assert wrapped.startswith('@layer ') and wrapped.endswith('}'), imported.group(1)
    compat = re.sub(r'/\*.*?\*/', '', (folder / 'classic-compat.css').read_text(), flags=re.S)
    assert re.findall(r'@import url\("[^"]+"\) layer\(classic\);', compat) and '@layer components {' in compat


def test_classic_pages_in_the_modern_shell_keep_their_spacing_and_contrast():
    """The modern reset zeroes heading and paragraph margins from a later layer than Bootstrap's, so on a page in the
    compatibility shell they would run together. The compat sheet puts Bootstrap's spacing back inside the classic
    content, lifts the faint grey outline button text, and lets a wide admin table opt out of the reading measure.
    """
    folder = REPO / 'app' / 'static' / 'css' / 'modern'
    compat = re.sub(r'/\*.*?\*/', '', (folder / 'classic-compat.css').read_text(), flags=re.S)
    layer = compat[compat.index('@layer components {'):]
    for rule in ('.m-compat-content :is(h1, h2, h3, h4, h5, h6) { margin: 0 0 0.5rem; }',
                 '.m-compat-content :is(p, dl, blockquote, figure) { margin: 0 0 1rem; }',
                 '.m-compat-content dd { margin: 0 0 0.5rem; }',
                 '.m-compat-content .btn-outline-secondary { --bs-btn-color: var(--m-color-text); }',
                 '.m-compat-content:has(.m-compat-wide) { max-width: none; }',
                 '--bs-btn-color: var(--m-color-link); --bs-btn-border-color: var(--m-color-link);',
                 '.m-compat-content .btn-outline-danger { --bs-btn-color: var(--m-color-danger); '
                 '--bs-btn-border-color: var(--m-color-danger); }',
                 '.m-compat-content { --bs-tertiary-bg: var(--m-color-surface-raised); '
                 '--bs-secondary-bg: var(--m-color-surface); }'):
        assert rule in layer, rule
    reset = (folder / 'reset.css').read_text()
    assert 'h1, h2, h3, h4, h5, h6, p, figure, blockquote, dl, dd { margin: 0; }' in reset   # what the rules undo


def test_a_two_label_toggle_shows_the_label_for_its_state():
    """timeline.html's composer box: one label shows when folded, the other when open, never both."""
    components = (REPO / 'app' / 'static' / 'css' / 'modern' / 'components.css').read_text()
    assert 'details:not([open]) > summary .m-when-open, details[open] > summary .m-when-closed { display: none; }' \
        in components


def test_every_modern_stylesheet_is_balanced():
    """A stray brace makes the browser drop the rule after it, silently: every sheet's blocks open and close."""
    for css in (REPO / 'app' / 'static' / 'css' / 'modern').glob('*.css'):
        text = re.sub(r'/\*.*?\*/', '', css.read_text(), flags=re.S)
        depth = 0
        for char in text:
            depth += {'{': 1, '}': -1}.get(char, 0)
            assert depth >= 0, css.name
        assert depth == 0, css.name


def test_fonts_are_served_from_this_site_with_their_licences():
    fonts = REPO / 'app' / 'static' / 'fonts' / 'modern'
    assert {p.name for p in fonts.iterdir()} >= {'Fraunces-latin-wght.woff2', 'SourceSerif4-latin-wght.woff2',
                                                 'OFL-Fraunces.txt', 'OFL-SourceSerif4.txt'}
    for css in (REPO / 'app' / 'static' / 'css' / 'modern').glob('*.css'):
        assert 'fonts.googleapis' not in css.read_text() and 'https://' not in css.read_text()


class TestCli:
    """`flask tokens`: setting, clearing and building."""
    @pytest.fixture(autouse=True)
    def commands(self, app):
        """Registers the commands unless an earlier test did: the app is shared."""
        from app.tokens.cli import register_token_commands
        if 'tokens' not in app.cli.commands:
            register_token_commands(app)

    def test_set_and_clear_a_domains_set(self, app, world):
        runner = app.test_cli_runner()
        domain = app.config['SERVER_NAME']
        result = runner.invoke(args=['tokens', 'set-domain', domain], input=json.dumps(default_data()))
        assert result.exit_code == 0 and 'token set stored' in result.output
        assert find('domain', 1).published == default_data()
        result = runner.invoke(args=['tokens', 'set-domain', domain], input='{"colour": 1}')
        assert result.exit_code == 1 and 'colour: unknown group' in result.output
        assert runner.invoke(args=['tokens', 'clear-domain', domain]).exit_code == 0
        assert db.session.query(TokenSet).filter_by(owner_kind='domain').count() == 0

    @pytest.mark.parametrize('command', ['set-domain', 'clear-domain'])
    def test_an_unknown_domain(self, app, world, command):
        result = app.test_cli_runner().invoke(args=['tokens', command, 'nowhere.example'], input='{}')
        assert result.exit_code == 1 and 'No domain nowhere.example' in result.output

    def test_build_default_writes_the_generated_file(self, app, monkeypatch, tmp_path):
        target = tmp_path / 'tokens.default.css'
        monkeypatch.setattr('app.tokens.cli.DEFAULT_CSS_PATH', str(target))
        result = app.test_cli_runner().invoke(args=['tokens', 'build-default'])
        assert result.exit_code == 0 and target.read_text() == default_css()


# The migrations' DDL is recorded, not run: the suite's workers share the database.

def load_migration(name):
    """The migration's module, by its file name."""
    path = REPO / 'migrations' / 'versions' / name
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def record(monkeypatch, migration, connection=None):
    """The list of DDL calls the migration makes from now on, recorded in place of running them."""
    ddl = []
    for name in ('add_column', 'drop_column', 'create_table', 'drop_table'):
        monkeypatch.setattr(migration.op, name, lambda *args, _name=name, **kwargs: ddl.append((_name, args)),
                            raising=False)
    if connection is not None:
        monkeypatch.setattr(migration.op, 'get_bind', lambda: connection, raising=False)
    return ddl


def test_the_domain_config_migration_gives_the_default_domain_classic(app, db_session, monkeypatch):
    from app.models import SiteDomain
    migration = load_migration('a3f7c1e9d2b4_domain_config_default_ui.py')
    assert (migration.revision, migration.down_revision) == ('a3f7c1e9d2b4', 'c4a9e2f7b6d1')
    db.session.add(SiteDomain(domain='sister.example', scheme='https'))
    db.session.commit()
    SiteDomain.query.filter_by(domain='sister.example').one().config()
    db.session.commit()
    db.session.execute(text('UPDATE domain_config SET default_ui = NULL, offer_modern_ui = NULL'))
    connection = db.session.connection()
    ddl = record(monkeypatch, migration, connection)
    migration.upgrade()
    assert [(kind, args[0], args[1].name) for kind, args in ddl] == [
        ('add_column', 'domain_config', 'default_ui'), ('add_column', 'domain_config', 'offer_modern_ui')]
    rows = connection.execute(text('SELECT site_domain_id IS NULL, default_ui, offer_modern_ui FROM domain_config')).all()
    assert sorted(rows) == [(False, None, None), (True, 'classic', False)]
    migration.downgrade()
    assert [args[1] for kind, args in ddl[2:]] == ['offer_modern_ui', 'default_ui']
    db.session.rollback()


def test_the_user_and_token_set_migrations(app, monkeypatch):
    user = load_migration('b4e8d2f0a3c5_user_ui.py')
    assert (user.revision, user.down_revision) == ('b4e8d2f0a3c5', 'a3f7c1e9d2b4')
    ddl = record(monkeypatch, user)
    user.upgrade()
    user.downgrade()
    assert [(kind, args[0]) for kind, args in ddl] == [('add_column', 'user'), ('drop_column', 'user')]
    assert ddl[0][1][1].server_default.arg == '' and ddl[0][1][1].nullable is False
    tokens = load_migration('c5f9e3a1b7d2_token_set.py')
    assert (tokens.revision, tokens.down_revision) == ('c5f9e3a1b7d2', 'b4e8d2f0a3c5')
    ddl = record(monkeypatch, tokens)
    tokens.upgrade()
    tokens.downgrade()
    assert [(kind, args[0]) for kind, args in ddl] == [('create_table', 'token_set'), ('drop_table', 'token_set')]


def test_the_show_scores_migration_gives_the_default_domain_always(app, db_session, monkeypatch):
    """The default domain shows scores as classic does; another inherits."""
    from app.models import SiteDomain
    migration = load_migration('d6a0f4b2c8e3_domain_config_show_scores.py')
    assert (migration.revision, migration.down_revision) == ('d6a0f4b2c8e3', 'c5f9e3a1b7d2')
    db.session.add(SiteDomain(domain='sister.example', scheme='https'))
    db.session.commit()
    SiteDomain.query.filter_by(domain='sister.example').one().config()
    db.session.commit()
    db.session.execute(text('UPDATE domain_config SET show_scores = NULL'))
    connection = db.session.connection()
    ddl = record(monkeypatch, migration, connection)
    migration.upgrade()
    assert [(kind, args[0], args[1].name) for kind, args in ddl] == [('add_column', 'domain_config', 'show_scores')]
    rows = connection.execute(text('SELECT site_domain_id IS NULL, show_scores FROM domain_config')).all()
    assert sorted(rows) == [(False, None), (True, 'always')]
    migration.downgrade()
    assert ddl[1] == ('drop_column', ('domain_config', 'show_scores'))
    db.session.rollback()


def test_the_timeline_seen_at_migration(app, monkeypatch):
    """When a member last saw the top of their Following timeline; NULL until they first open it."""
    migration = load_migration('e7b1c5d3a9f4_user_timeline_seen_at.py')
    assert (migration.revision, migration.down_revision) == ('e7b1c5d3a9f4', 'd6a0f4b2c8e3')
    ddl = record(monkeypatch, migration)
    migration.upgrade()
    migration.downgrade()
    assert [(kind, args[0]) for kind, args in ddl] == [('add_column', 'user'), ('drop_column', 'user')]
    assert ddl[0][1][1].name == 'timeline_seen_at' and ddl[0][1][1].nullable is True
    assert ddl[1][1] == ('user', 'timeline_seen_at')


def test_the_media_caption_migration(app, monkeypatch):
    """Caption tracks, which go with their post."""
    migration = load_migration('f1a8c3e6b2d9_media_caption.py')
    assert (migration.revision, migration.down_revision) == ('f1a8c3e6b2d9', 'e7b1c5d3a9f4')
    ddl = record(monkeypatch, migration)
    indexes = []
    monkeypatch.setattr(migration.op, 'create_index', lambda name, *args, **kwargs: indexes.append(('create', name)), raising=False)
    monkeypatch.setattr(migration.op, 'drop_index', lambda name, *args, **kwargs: indexes.append(('drop', name)), raising=False)
    migration.upgrade()
    migration.downgrade()
    assert [(kind, args[0]) for kind, args in ddl] == [('create_table', 'media_caption'), ('drop_table', 'media_caption')]
    assert indexes == [('create', 'ix_media_caption_post_id'), ('create', 'ix_media_caption_user_id'),
                       ('drop', 'ix_media_caption_user_id'), ('drop', 'ix_media_caption_post_id')]


def test_the_profile_customization_migration(app, monkeypatch):
    """Ordered and verified fields, pins, the featured section and the profile's style."""
    migration = load_migration('a2c4e6b8d1f3_profile_customization.py')
    assert (migration.revision, migration.down_revision) == ('a2c4e6b8d1f3', 'f1a8c3e6b2d9')
    ddl = record(monkeypatch, migration)
    indexes = []
    monkeypatch.setattr(migration.op, 'create_index', lambda name, *a, **k: indexes.append(name), raising=False)
    monkeypatch.setattr(migration.op, 'drop_index', lambda name, *a, **k: indexes.append(name), raising=False)
    migration.upgrade()
    migration.downgrade()
    added = [(args[0], args[1].name) for kind, args in ddl if kind == 'add_column']
    assert added == [('user_extra_field', 'position'), ('user_extra_field', 'verified_at'),
                     ('user_extra_field', 'checked_at'), ('user', 'profile_style'), ('user', 'profiles_layout')]
    assert [args[0] for kind, args in ddl if kind == 'create_table'] == ['profile_pin', 'profile_feature']
    assert [args[0] for kind, args in ddl if kind == 'drop_table'] == ['profile_feature', 'profile_pin']
    assert [args for kind, args in ddl if kind == 'drop_column'][0] == ('user', 'profiles_layout')
    assert len(indexes) == 6


def test_the_community_theming_migration(app, monkeypatch):
    """Drafts and history, a community's appearance, default sort and mode."""
    migration = load_migration('b3d5f7a9c2e4_community_theming.py')
    assert (migration.revision, migration.down_revision) == ('b3d5f7a9c2e4', 'a2c4e6b8d1f3')
    ddl = record(monkeypatch, migration)
    other = []
    for name in ('alter_column', 'create_foreign_key', 'drop_constraint', 'execute'):
        monkeypatch.setattr(migration.op, name, lambda *a, _name=name, **k: other.append((_name, a, k)), raising=False)
    migration.upgrade()
    migration.downgrade()
    added = [(args[0], args[1].name) for kind, args in ddl if kind == 'add_column']
    assert added == [('token_set', 'draft'), ('token_set', 'draft_updated_at'), ('token_set', 'published_by_id'),
                     ('community', 'appearance'), ('community', 'default_sort'), ('community', 'default_mode')]
    assert [args[0] for kind, args in ddl if kind == 'create_table'] == ['token_set_version']
    assert [args[0] for kind, args in ddl if kind == 'drop_table'] == ['token_set_version']
    assert len([args for kind, args in ddl if kind == 'drop_column']) == 6
    assert [(name, k.get('nullable')) for name, a, k in other if name == 'alter_column'] == [('alter_column', True),
                                                                                           ('alter_column', False)]
    assert [name for name, a, k in other][-2:] == ['execute', 'alter_column']


def test_the_merged_view_theme_migration(app, monkeypatch):
    """Which theme a merged community page shows."""
    migration = load_migration('c4e6a8b0d2f5_merged_view_theme.py')
    assert (migration.revision, migration.down_revision) == ('c4e6a8b0d2f5', 'b3d5f7a9c2e4')
    ddl = record(monkeypatch, migration)
    migration.upgrade()
    migration.downgrade()
    assert [(kind, args[0]) for kind, args in ddl] == [('create_table', 'merged_view_theme'),
                                                      ('drop_table', 'merged_view_theme')]
