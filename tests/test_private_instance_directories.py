"""A private instance's directories and wiki pages are closed to an anonymous visitor: the instances it federates with,
a peer's overview, people and posts, the domains its posts link to, and community wikis. They use
`login_required_if_private_instance`, because a member opens them in a browser.

The last test sweeps app/*/routes.py: a GET route that renders a template or JSON needs a gate, or a stated reason to be
public. It skips the ActivityPub, auth, API and admin blueprints.

The sitemap stays reachable, but on a private instance it lists only what a logged-out reader may open there, never a
post or a community.
"""
import pytest

from app import db
from app.models import CommunityWikiPage, Site
from tests.factories import make_community, make_instance, make_post, make_site, make_user

HOST = 'test.piefed.local'
PEER = 'peer.example'
SECRET = 'SECRET TITLE'
WIKI = 'SECRET WIKI BODY'


@pytest.fixture
def seeded(app, db_session):
    """A remote author's post in a public community that has a wiki page."""
    from types import SimpleNamespace

    make_site()
    site = db.session.get(Site, 1)
    make_instance(HOST, software='piefed')
    peer = make_instance(PEER, software='lemmy')
    author = make_user(peer, 'author')
    author.ap_profile_id = f'https://{PEER}/u/author'
    author.ap_domain = PEER
    community = make_community('general')
    community.private = False
    post = make_post(community, author, f'https://{PEER}/p/1', title=SECRET)
    page = CommunityWikiPage(community_id=community.id, slug='rules', title='Rules',
                             body=WIKI, body_html=f'<p>{WIKI}</p>')
    db.session.add(page)
    db.session.commit()
    return SimpleNamespace(site=site, community=community, author=author, post=post,
                           peer=peer)


URLS = {
    'the instance list': '/instances',
    "a peer's overview": f'/instance/{PEER}',
    "a peer's people": f'/instance/{PEER}/people',
    'the interesting people list': '/instance/people/interesting',
    "a peer's posts": f'/instance/{PEER}/posts',
    "a community's wiki page": '/community/general/wiki/rules',
    'the domain list': '/domains',
}
NAMES = list(URLS)


class TestAPrivateInstance:
    """An anonymous visitor is sent to the login page; a member still gets every page."""
    @pytest.mark.parametrize('name', NAMES)
    def test_an_anonymous_visitor_is_sent_to_the_login_page(self, app, seeded, name):
        seeded.site.private_instance = True
        db.session.commit()

        response = app.test_client().get(URLS[name])

        assert response.status_code == 302
        assert '/auth/login' in response.headers['Location']

    def test_the_peer_post_list_no_longer_serves_a_post(self, app, seeded):
        seeded.site.private_instance = True
        db.session.commit()

        body = app.test_client().get(f'/instance/{PEER}/posts').get_data(as_text=True)

        assert SECRET not in body

    def test_the_wiki_page_no_longer_serves_its_body(self, app, seeded):
        seeded.site.private_instance = True
        db.session.commit()

        body = app.test_client().get(
            '/community/general/wiki/rules').get_data(as_text=True)

        assert WIKI not in body

    def test_a_logged_in_member_still_gets_all_seven(self, app, seeded):
        seeded.site.private_instance = True
        db.session.commit()
        client = app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(seeded.author.id)
            session['_fresh'] = True

        for name in NAMES:
            assert client.get(URLS[name]).status_code == 200, name


class TestAPublicInstance:
    """The controls: the same pages answer anyone, with their content."""
    @pytest.mark.parametrize('name', NAMES)
    def test_every_one_of_them_still_answers(self, app, seeded, name):
        seeded.site.private_instance = False
        db.session.commit()

        assert app.test_client().get(URLS[name]).status_code == 200

    def test_the_post_list_and_the_wiki_still_serve_their_content(self, app, seeded):
        seeded.site.private_instance = False
        db.session.commit()
        client = app.test_client()

        assert SECRET in client.get(f'/instance/{PEER}/posts').get_data(as_text=True)
        assert WIKI in client.get(
            '/community/general/wiki/rules').get_data(as_text=True)


def test_a_private_instance_s_sitemap_lists_no_post_or_community(app, seeded):
    """Fetched once while the instance is public, because the route is cached and that copy must not answer for the
    private instance.
    """
    from app import cache

    cache.clear()
    seeded.site.private_instance = False
    db.session.commit()
    client = app.test_client()
    public = client.get('/sitemap.xml')
    assert public.status_code == 200 and '/c/general' in public.get_data(as_text=True)

    seeded.site.private_instance = True
    db.session.commit()

    private = client.get('/sitemap.xml')
    assert private.status_code == 200
    body = private.get_data(as_text=True)
    assert '/c/general' not in body and '/post/' not in body and SECRET not in body
    assert body.count('<loc>') == 1 and '/about</loc>' in body


def test_the_seven_routes_carry_the_decorator():
    """Read from the source, so a dropped decorator fails here by name."""
    import ast
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    expected = {('app/instance/routes.py', 'list_instances'),
                ('app/instance/routes.py', 'instance_overview'),
                ('app/instance/routes.py', 'instance_people'),
                ('app/instance/routes.py', 'instance_people_top'),
                ('app/instance/routes.py', 'instance_posts'),
                ('app/community/routes.py', 'community_wiki_view'),
                ('app/domain/routes.py', 'domains'),
                # serves a post's whole thread; its other checks are about the community and the post, not the instance
                ('app/post/routes.py', 'post_lazy_replies')}

    for path, name in expected:
        tree = ast.parse((root / path).read_text())
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef) and n.name == name)
        decorators = {d.id for d in fn.decorator_list if isinstance(d, ast.Name)}

        assert 'login_required_if_private_instance' in decorators, f'{path}:{name}'


def test_no_get_route_outside_the_known_list_is_ungated():
    """Every GET route in `app/*/routes.py` that renders a template or returns JSON must carry a gate, or be listed here
    with a reason. Routes that also declare POST are included.
    """
    import ast
    import pathlib

    GATES = {'login_required', 'permission_required', 'admin_required', 'staff_required',
             'login_required_if_private_instance', 'refuse_if_private_instance',
             'jwt_required',
             'require_oauth'}   # an OAuth token (app/oauth_server/protect.py); optional=True still refuses on a private instance
    # Public by design. Each group says why.
    PUBLIC = {
        # served to anyone, by definition: the instance's own public documents
        ('main', 'about_page'), ('main', 'privacy'), ('main', 'robots'),
        ('main', 'sitemap'),   # on a private instance it lists only what a logged-out reader may open
        ('main', 'security'), ('main', 'rsl'),
        ('main', 'keyboard_shortcuts'), ('main', 'content_warning'),
        ('main', 'anoobis'), ('main', 'bot_challenge_result'),
        # operational, no instance content
        ('main', 'health'), ('main', 'health2'), ('main', 'service_worker'),
        ('tokens', 'schema'),   # the modern UI token format, a fixed JSON Schema: no instance content
        ('main', 'static_manifest'), ('main', 'instance_actor'), ('main', 'instance_actor_outbox'), ('main', 'site_outbox'), ('main', 'honey_pot'),
        ('main', 'share'), ('main', 'test'), ('main', 'test_email'),
        ('main', 'test_redis'), ('main', 'test_ip'), ('main', 'test_s3'),
        ('main', 'test_hashing'), ('main', 'test_ldap'), ('main', 'test_ldap_login'),
        ('main', 'test_libretranslate'),
        # menu fragments: they render the viewer's OWN menu, and are behind the pages
        # that use them
        ('main', 'communities_menu'), ('main', 'explore_menu'), ('main', 'topics_menu'),
        ('main', 'feeds_menu'),
        # unsubscribe links arrive by email and carry their own token
        ('user', 'user_newsletter_unsubscribe'),
        ('user', 'user_email_notifs_unsubscribe'),
        # redirects and lookups that resolve an actor to a url, no content rendered
        ('user', 'fediverse_redirect'), ('user', 'lookup'), ('community', 'lookup'),
        ('feed', 'lookup'), ('community', 'community_changed'),
        ('community', 'get_sidebar'),
        # coming back from a provider, with no session yet on a private paid domain; it says nothing but thanks or sorry
        ('payments', 'result'),
        # RFC 8414: where an app finds the OAuth endpoints, before anyone signs in; no instance content
        ('oauth_server', 'authorization_server_metadata'),
        # ActivityPub and auth blueprints answer machines and anonymous visitors by design
    }
    SKIP_BLUEPRINTS = {'activitypub', 'auth', 'api', 'admin'}

    root = pathlib.Path(__file__).resolve().parent.parent
    ungated = []
    for path in sorted((root / 'app').glob('*/routes.py')):
        blueprint = path.parent.name
        if blueprint in SKIP_BLUEPRINTS:
            continue
        src = path.read_text()
        tree = ast.parse(src)
        for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            gets, names = False, []
            for d in fn.decorator_list:
                name = d.id if isinstance(d, ast.Name) else None
                if isinstance(d, ast.Call):
                    f = d.func
                    name = f.attr if isinstance(f, ast.Attribute) else getattr(f, 'id', None)
                    if name == 'route':
                        methods = ['GET']
                        for k in d.keywords:
                            if k.arg == 'methods' and isinstance(k.value, (ast.List, ast.Tuple)):
                                methods = [e.value for e in k.value.elts
                                           if isinstance(e, ast.Constant)]
                        if 'GET' in methods:
                            gets = True
                if name:
                    names.append(name)
            if not gets or (set(names) & GATES):
                continue
            body = ast.get_source_segment(src, fn) or ''
            if 'render_template' not in body and 'jsonify' not in body:
                continue
            if (blueprint, fn.name) in PUBLIC:
                continue
            ungated.append(f'{blueprint}/{fn.name}')

    assert ungated == [], (
        'GET routes that render content with no gate and no stated reason: '
        + ', '.join(ungated))
