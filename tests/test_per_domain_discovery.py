"""Each federating domain answers WebFinger, host-meta, NodeInfo and the site documents for itself.

shop.example federates beside the primary domain and has a goldie and a goldart of its own (`shop_rows`). Nothing it
publishes may name the primary domain; the site is named after that domain (`site_named_first`), so a copied site name
is caught too. Every cached copy is keyed by the host. The primary domain's own documents stay their golden copies
(tests/test_c3_golden_documents.py). The onion is local-only and answers none of these to anyone.
"""
import json

import pytest
from cachelib import SimpleCache
from flask import g

import app.api.alpha.routes as alpha_routes
from app import cache, db
from app.api.alpha.views import site_view
from app.models import BannedInstances, Emoji, Instance, Site, SiteDomain
from app.storefront import clear_domain_cache, domain_for_host
from app.utils import get_setting
from tests.factories import make_post
from tests.test_c3_golden_documents import AP, DISCOVERY_PATHS, SHOP, golden_copy
from tests.test_onion_guard_limits import PROXY, a_session, onion_get
from tests.test_per_domain_actor_documents import SHOP_BASE, site_named_first
from tests.two_domains import FIRST, ONION, request_on

pytestmark = pytest.mark.usefixtures('golden_site', 'shop_rows', 'site_named_first')


@pytest.fixture(autouse=True)
def onion_proxy(app, monkeypatch):
    monkeypatch.setitem(app.config, 'ONION_PROXY_IP', PROXY)


@pytest.fixture
def real_cache(app, monkeypatch):
    """A working cache for one test. conftest's NullCache stores nothing, so a cached copy answering the wrong host
    could not show.
    """
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())


def get(app, path, host=SHOP):
    return app.test_client().get(path, base_url=f'https://{host}')


def shop_body(app, path) -> bytes:
    response = get(app, path)
    assert response.status_code == 200, path
    assert FIRST.encode() not in response.data   # the primary domain's host is nowhere in the shop's answer
    return response.data


def webfinger(resource: str) -> str:
    return f'/.well-known/webfinger?resource={resource}'


def test_the_shops_account_answers_webfinger_with_the_shops_subject_and_links(app):
    answer = json.loads(shop_body(app, webfinger(f'acct:goldie@{SHOP}')))
    assert answer == {
        'subject': f'acct:goldie@{SHOP}',
        'aliases': [f'{SHOP_BASE}/u/goldie'],
        'links': [
            {'rel': 'http://webfinger.net/rel/profile-page', 'type': 'text/html', 'href': f'{SHOP_BASE}/u/goldie'},
            {'rel': 'self', 'type': 'application/activity+json', 'href': f'{SHOP_BASE}/u/goldie',
             'properties': {'https://www.w3.org/ns/activitystreams#type': 'Person'}},
            {'rel': 'https://w3id.org/fep/3b86/Create', 'template': f'{SHOP_BASE}/share?url={{object}}'},
        ]}


@pytest.mark.parametrize('resource', [f'acct:goldart@{SHOP}', f'{SHOP_BASE}/c/goldart'])
def test_the_shops_community_answers_webfinger_with_the_shops_subject_and_links(app, resource):
    answer = json.loads(shop_body(app, webfinger(resource)))
    assert answer['subject'] == f'acct:goldart@{SHOP}'
    assert answer['aliases'] == [f'{SHOP_BASE}/c/goldart']
    assert [link.get('href') for link in answer['links']] == [f'{SHOP_BASE}/c/goldart'] * 2 + [None]
    assert answer['links'][1]['properties'] == {'https://www.w3.org/ns/activitystreams#type': 'Group'}
    assert answer['links'][2] == {'rel': 'https://w3id.org/fep/3b86/Follow', 'template': '{object}/subscribe'}


def test_the_shops_instance_actor_answers_webfinger_for_the_shop(app):
    answer = json.loads(shop_body(app, webfinger(f'acct:{SHOP}@{SHOP}')))
    assert answer == {
        'subject': f'acct:{SHOP}@{SHOP}',
        'aliases': [f'{SHOP_BASE}/actor'],
        'links': [
            {'rel': 'http://webfinger.net/rel/profile-page', 'type': 'text/html', 'href': f'{SHOP_BASE}/about'},
            {'rel': 'self', 'type': 'application/activity+json', 'href': f'{SHOP_BASE}/actor'},
        ]}


@pytest.mark.parametrize('host, resource', [
    (FIRST, f'acct:goldie@{SHOP}'), (FIRST, f'acct:goldart@{SHOP}'), (FIRST, f'{SHOP_BASE}/u/goldie'),
    (FIRST, f'acct:{SHOP}@{SHOP}'),
    (SHOP, f'acct:goldie@{FIRST}'), (SHOP, f'acct:goldart@{FIRST}'), (SHOP, f'https://{FIRST}/u/goldie'),
    (SHOP, f'acct:{FIRST}@{FIRST}'), (SHOP, f'acct:{SHOP}@{FIRST}'), (FIRST, f'acct:{FIRST}@{SHOP}'),
    # the shop has no feed, whatever its name
    (SHOP, f'acct:~goldfeed@{SHOP}'), (SHOP, f'acct:goldfeed@{SHOP}'), (SHOP, f'acct:~goldfeed@{FIRST}'),
])
def test_webfinger_answers_only_for_a_row_on_the_domain_asked(app, host, resource):
    """A resource on another of our domains is that domain's to answer. Asked of this one it is a 404, as an unknown
    account is.
    """
    assert get(app, webfinger(resource), host=host).status_code == 404


@pytest.mark.parametrize('resource', [f'acct:goldie@{FIRST}', f'acct:goldie@{SHOP}', f'acct:{ONION}@{ONION}',
                                      f'acct:goldie@{ONION}'])
def test_the_onion_answers_no_webfinger(app, two_domains, resource):
    two_domains.local_user('goldie', two_domains.domains[1])
    client = app.test_client()
    a_session(client)
    assert onion_get(client, webfinger(resource), headers={}).status_code == 404
    assert get(app, webfinger(resource), host=FIRST).status_code == (200 if FIRST in resource else 404)


@pytest.mark.usefixtures('real_cache')
@pytest.mark.parametrize('first, second', [(SHOP, FIRST), (FIRST, SHOP)])
def test_a_webfinger_answer_is_remembered_per_host(app, first, second):
    """Each host gives its own answer to the same resource, whichever is asked first."""
    expected = {SHOP: 200, FIRST: 404}
    for host in (first, second, first):
        assert get(app, webfinger(f'acct:goldie@{SHOP}'), host=host).status_code == expected[host], host


def test_the_shops_host_meta_points_at_the_shops_webfinger(app):
    template = f'{SHOP_BASE}/.well-known/webfinger?resource={{uri}}'
    assert f'template="{template}"'.encode() in shop_body(app, '/.well-known/host-meta')
    assert json.loads(shop_body(app, '/.well-known/host-meta.json')) == {'links': [{'rel': 'lrdd',
                                                                                     'template': template}]}


def test_the_shops_nodeinfo_index_links_the_shops_nodeinfo(app):
    links = json.loads(shop_body(app, '/.well-known/nodeinfo'))['links']
    assert [link['href'] for link in links] == [f'{SHOP_BASE}/nodeinfo/2.0', f'{SHOP_BASE}/nodeinfo/2.1']


@pytest.fixture
def shop_post(app, golden_site, shop_rows):
    """A post by the shop's goldie, so the two domains' post counts differ."""
    shop, user, community = shop_rows
    make_post(community, user, f'{SHOP_BASE}/post/1')
    cache.clear()


@pytest.mark.usefixtures('shop_post')
@pytest.mark.parametrize('path', ['/nodeinfo/2.0', '/nodeinfo/2.1', '/nodeinfo/2.0.json', '/nodeinfo/2.1.json'])
def test_nodeinfo_counts_each_domains_own_accounts_and_content(app, path):
    shop = json.loads(shop_body(app, path))['usage']
    first = json.loads(get(app, path, host=FIRST).data)['usage']
    assert shop == {'users': {'total': 1, 'activeHalfyear': 1, 'activeMonth': 1}, 'localPosts': 1,
                    'localComments': 0}
    # the primary domain counts its own goldie only, not the shop's as well
    assert first == {'users': {'total': 1, 'activeHalfyear': 1, 'activeMonth': 1}, 'localPosts': 0,
                    'localComments': 0}


@pytest.mark.usefixtures('shop_post')
def test_the_shops_mastodon_instance_document_is_the_shops(app):
    document = json.loads(shop_body(app, '/api/v1/instance'))
    assert {key: document[key] for key in ('title', 'uri', 'stats', 'registrations', 'approval_required')} == {
        'title': SHOP, 'uri': SHOP, 'stats': {'user_count': 1, 'status_count': 1, 'domain_count': 1},
        'registrations': False, 'approval_required': False}
    # nothing of the primary domain's site
    assert document['short_description'] == '' and document['description'] == '' and document['email'] == ''
    assert document['thumbnail'].endswith('/static/images/piefed_logo_icon_t_512.png')
    assert json.loads(get(app, '/api/v1/instance', host=FIRST).data)['stats']['status_count'] == 0


@pytest.mark.usefixtures('shop_post')
def test_the_shops_lemmy_site_document_is_the_shops(app, shop_rows):
    shop = shop_rows[0]
    document = json.loads(shop_body(app, '/api/v3/site'))
    site = document['site_view']['site']
    assert site['name'] == SHOP
    assert site['actor_id'] == f'{SHOP_BASE}/'
    assert site['inbox_url'] == f'{SHOP_BASE}/inbox'
    assert site['icon'] == f'{SHOP_BASE}/static/images/piefed_logo_icon_t_75.png'
    assert site['public_key'] == db.session.get(SiteDomain, shop.id).public_key and site['public_key']
    assert site['description'] == 'Fixed for the golden copies'   # the description is shared
    counts = document['site_view']['counts']
    assert (counts['users'], counts['posts'], counts['comments'], counts['communities']) == (1, 1, 0, 1)
    assert document['admins'] == []   # the only admin is the primary domain's


def test_the_shops_custom_emojis_are_served_on_the_shop(app):
    """Emoji are the site's, shared by every domain. The same files are served on each host, so a sister domain names
    them on itself. Another server's emoji stay its own.
    """
    db.session.add(Emoji(token=':gold:', url=f'https://{FIRST}/static/media/emoji/gold.png', category='shiny',
                         instance_id=1))
    db.session.add(Emoji(token=':far:', url='https://peer.example/emoji/far.png', instance_id=1))
    db.session.commit()
    emojis = {emoji['custom_emoji']['shortcode']: emoji['custom_emoji']['image_url']
              for emoji in json.loads(shop_body(app, '/api/v3/site'))['custom_emojis']}
    assert emojis == {'gold': f'{SHOP_BASE}/static/media/emoji/gold.png', 'far': 'https://peer.example/emoji/far.png'}
    first = json.loads(get(app, '/api/v3/site', host=FIRST).data)['custom_emojis']
    assert first[0]['custom_emoji']['image_url'] == f'https://{FIRST}/static/media/emoji/gold.png'


def test_the_alpha_site_view_names_the_shop(app, shop_rows):
    with request_on(app, shop_rows[0]):
        g.site = db.session.get(Site, 1)
        site = site_view(None)['site']
    assert site['name'] == SHOP
    assert site['actor_id'] == f'{SHOP_BASE}/'
    assert site['icon'] == f'{SHOP_BASE}/static/images/piefed_logo_icon_t_75.png'
    with request_on(app, domain_for_host(FIRST)):
        g.site = db.session.get(Site, 1)
        first_site = site_view(None)['site']
    assert (first_site['name'], first_site['actor_id']) == (FIRST, f'https://{FIRST}/')


CACHED = ['/.well-known/host-meta', '/.well-known/host-meta.json', '/.well-known/nodeinfo', '/nodeinfo/2.0',
          '/nodeinfo/2.0.json', '/nodeinfo/2.1', '/nodeinfo/2.1.json', '/api/v1/instance', '/api/v3/site']


@pytest.mark.usefixtures('real_cache')
@pytest.mark.parametrize('path', CACHED)
@pytest.mark.parametrize('shop_first', [True, False])
def test_each_host_gets_its_own_cached_copy(app, path, shop_first):
    """Two hosts in a row each get their own body, in either order, and again from the cache."""
    bodies = {}
    for host in ((SHOP, FIRST) if shop_first else (FIRST, SHOP)) * 2:
        response = get(app, path, host=host)
        assert response.status_code == 200, (host, path)
        assert bodies.setdefault(host, response.data) == response.data
    assert FIRST.encode() not in bodies[SHOP]
    assert SHOP.encode() not in bodies[FIRST]


@pytest.mark.usefixtures('real_cache')
@pytest.mark.parametrize('path', CACHED)
def test_the_onion_answers_no_discovery_document(app, path):
    """The onion federates with no one, so it describes no server to one: 404, as its instance actor is."""
    client = app.test_client()
    a_session(client)
    assert onion_get(client, path, headers={}).status_code == 404
    assert get(app, path, host=FIRST).status_code == 200   # and the 404 is not the primary domain's cached answer


@pytest.mark.parametrize('name, path', sorted(DISCOVERY_PATHS.items()))
def test_default_domains_discovery_documents_stay_their_golden_copies_beside_the_shops(app, name, path):
    """The primary domain's answers are unchanged by the shop's goldie and goldart. The site has the name it had when
    the golden copies were captured.
    """
    db.session.get(Site, 1).name = 'Golden Site'
    db.session.commit()
    cache.clear()
    if 'goldfeed' not in path:   # the shop has no feed
        shop_body(app, path.replace(FIRST, SHOP))   # the shop's answer, cached first
    response = get(app, path, host=FIRST)
    assert response.status_code == 200
    assert response.data == golden_copy(name)


@pytest.fixture
def alpha_api(app, monkeypatch):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    monkeypatch.setattr(alpha_routes, 'get_setting', lambda name, default=None:
                        True if name == 'enable_instance_chooser' else get_setting(name, default))


def alpha_get(app, path, host):
    g.site = db.session.get(Site, 1)
    response = get(app, path, host=host)
    assert response.status_code == 200, (path, host, response.status_code)
    return response


@pytest.mark.usefixtures('alpha_api')
def test_the_shops_alpha_site_documents_name_only_the_shop(app, two_domains, shop_rows):
    """The shop names none of the primary domain's admins, and counts its own two accounts, where the primary domain has
    one.
    """
    two_domains.local_user('extra', shop_rows[0])
    site = alpha_get(app, '/api/alpha/site', SHOP)
    assert FIRST.encode() not in site.data
    assert site.get_json()['admins'] == []
    assert (site.get_json()['site']['name'], site.get_json()['site']['user_count']) == (SHOP, 2)
    chooser = alpha_get(app, '/api/alpha/site/instance_chooser', SHOP)
    assert FIRST.encode() not in chooser.data
    assert (chooser.get_json()['name'], chooser.get_json()['mau']) == (SHOP, 2)
    first_site = alpha_get(app, '/api/alpha/site', FIRST).get_json()
    assert [admin['person']['actor_id'] for admin in first_site['admins']] == [f'https://{FIRST}/u/goldie']
    assert (first_site['site']['name'], first_site['site']['user_count']) == (FIRST, 1)
    first_chooser = alpha_get(app, '/api/alpha/site/instance_chooser', FIRST).get_json()
    assert (first_chooser['name'], first_chooser['mau']) == (FIRST, 1)


@pytest.fixture
def shop_admin_only(app, golden_site, shop_rows):
    """Sign-up open on the default domain, the shop's accounts made by an admin only (its registration mode Closed)."""
    db.session.get(Site, 1).registration_mode = 'RequireApplication'
    db.session.get(SiteDomain, shop_rows[0].id).registration_mode = 'Closed'
    db.session.commit()
    clear_domain_cache()
    cache.clear()


@pytest.mark.usefixtures('shop_admin_only')
def test_a_shop_that_takes_no_sign_ups_says_so(app):
    """A domain's own registration mode decides, not the Site row's."""
    for path in ('/nodeinfo/2.0', '/nodeinfo/2.1'):
        assert json.loads(shop_body(app, path))['openRegistrations'] is False
        assert json.loads(get(app, path, host=FIRST).data)['openRegistrations'] is True
    shop = json.loads(shop_body(app, '/api/v1/instance'))
    assert (shop['registrations'], shop['approval_required']) == (False, False)
    first = json.loads(get(app, '/api/v1/instance', host=FIRST).data)
    assert (first['registrations'], first['approval_required']) == (True, True)
    assert json.loads(shop_body(app, '/api/v3/site'))['site_view']['local_site']['registration_mode'] == 'Closed'
    assert json.loads(get(app, '/api/v3/site', host=FIRST).data)['site_view']['local_site']['registration_mode'] == \
        'RequireApplication'


@pytest.mark.usefixtures('real_cache')
@pytest.mark.parametrize('path', ['/api/v1/instance/domain_blocks', '/api/v3/federated_instances'])
@pytest.mark.parametrize('shop_first', [True, False])
def test_the_site_lists_are_cached_per_host(app, path, shop_first):
    """Each host keeps its own cached copy. A ban made after the first host's copy was cached shows only on the second
    host, whose copy is made after it.
    """
    first, second = (SHOP, FIRST) if shop_first else (FIRST, SHOP)
    before = get(app, path, host=first)
    assert before.status_code == 200
    db.session.add(Instance(domain='banned.example', software='lemmy'))
    db.session.add(BannedInstances(domain='banned.example', reason='spam'))
    db.session.commit()
    assert b'banned.example' in get(app, path, host=second).data
    assert get(app, path, host=first).data == before.data


def test_the_feeds_document_is_each_federating_domains_own(app):
    """/feeds as ActivityPub is the asked domain's site document."""
    shop = app.test_client().get('/feeds', headers=AP, base_url=SHOP_BASE)
    assert shop.status_code == 200 and json.loads(shop.data)['site_view']['site']['actor_id'] == f'{SHOP_BASE}/'
    first = app.test_client().get('/feeds', headers=AP, base_url=f'https://{FIRST}')
    assert first.status_code == 200 and json.loads(first.data)['site_view']['site']['actor_id'] == f'https://{FIRST}/'


@pytest.mark.usefixtures('real_cache')
@pytest.mark.parametrize('path', ['/api/v1/instance/domain_blocks', '/api/v3/federated_instances'])
@pytest.mark.parametrize('first_first', [True, False])
def test_the_onion_serves_no_block_or_peer_list(app, path, first_first):
    """The onion federates with no one, so it lists no server's blocks or peers, and the primary domain's cached copy
    never answers it.
    """
    client = app.test_client()
    a_session(client)
    for host in ((FIRST, ONION) if first_first else (ONION, FIRST)) * 2:
        if host == ONION:
            assert onion_get(client, path, headers={}).status_code == 404
        else:
            assert get(app, path, host=FIRST).status_code == 200
    assert get(app, path, host=SHOP).status_code == 200
