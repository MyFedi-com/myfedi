"""An account's or community's ActivityPub document names its own domain (plan C3, task 2).

shop.example federates beside the primary domain. Owner ruling: nothing a sister domain federates names the primary domain, so every
URL in a shop account's or community's document, its collections, the Group Update it sends and the shop's instance
actor is on shop.example, and none of those bodies holds the primary domain's host (the test app's SERVER_NAME) at all.
The primary domain's own documents are pinned byte for byte in tests/test_c3_golden_documents.py. The onion never federates,
so its instance actor answers no other server."""
import json
from unittest.mock import MagicMock, patch

import pytest
from cachelib import SimpleCache
from flask import g

import app.shared.tasks.groups as groups_module
from app import cache, cli, db
from app.models import Community, CommunityMember, File, Instance, Language, Site, SiteDomain, User, UserExtraField
from app.shared.tasks.groups import edit_community
from app.storefront import primary_domain, domain_for_host
from tests.factories import COMMUNITY_ADMINISTRATION, grant_permissions, a_keypair, grant_permission, make_user
from tests.test_dev_tools import csrf
from tests.test_c3_golden_documents import AP, CREATED, SHOP, UPDATED, pem
from tests.test_onion_guard_limits import PROXY, a_session, onion_get
from tests.two_domains import FIRST

pytestmark = pytest.mark.usefixtures('golden_site')

SHOP_BASE = f'https://{SHOP}'


@pytest.fixture(autouse=True)
def onion_proxy(app, monkeypatch):
    monkeypatch.setitem(app.config, 'ONION_PROXY_IP', PROXY)


@pytest.fixture
def real_cache(app, monkeypatch):
    """A working cache for one test: conftest's NullCache stores nothing, so a cached copy answering the wrong host
    could not show (as tests/test_per_domain_discovery.py's)."""
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())


@pytest.fixture
def site_named_first(app):
    """Site row 1 named as prod's is (Site.name 'the primary domain'), so a document that copies the site name onto a sister
    domain names the primary domain and the full-body check sees it."""
    db.session.get(Site, 1).name = FIRST
    db.session.commit()
    cache.clear()


def served(app, path, host=SHOP):
    response = app.test_client().get(path, headers=AP, base_url=f'https://{host}')
    assert response.status_code == 200, (path, response.status_code)
    return response


def assert_on_shop(body: bytes):
    assert FIRST.encode() not in body   # the primary domain's host is nowhere in the document, in any field


def on_shop(url: str) -> bool:
    return url == SHOP_BASE or url.startswith(f'{SHOP_BASE}/') or url.startswith(f'{SHOP_BASE}#')


def test_a_shop_accounts_document_names_only_shop(app, shop_rows):
    response = served(app, '/u/goldie')
    assert_on_shop(response.data)
    document = json.loads(response.data)
    for field in ('id', 'inbox', 'outbox', 'followers', 'following', 'liked'):
        assert on_shop(document[field]), field
    assert document['id'] == f'{SHOP_BASE}/u/goldie'
    assert document['endpoints'] == {'sharedInbox': f'{SHOP_BASE}/inbox',   # C2S: the OAuth server of its domain
                                     'oauthAuthorizationEndpoint': f'{SHOP_BASE}/oauth/authorize',
                                     'oauthTokenEndpoint': f'{SHOP_BASE}/oauth/token',
                                     'uploadMedia': f'{SHOP_BASE}/u/goldie/media',   # C2S stage 20, on its domain
                                     'proxyUrl': f'{SHOP_BASE}/u/goldie/proxy'}   # C2S stage 26, likewise
    assert document['publicKey']['id'] == f'{SHOP_BASE}/u/goldie#main-key'
    assert document['publicKey']['owner'] == f'{SHOP_BASE}/u/goldie'
    assert document['icon']['url'] == f'{SHOP_BASE}/static/media/users/sh/op/avatar.webp'
    assert document['image']['url'] == f'{SHOP_BASE}/static/media/users/sh/op/cover.webp'
    assert document['attributionDomains'] == [SHOP]
    assert response.headers['Link'] == f'<{SHOP_BASE}/u/goldie>; rel="alternate"; type="text/html"'


def test_a_shop_communitys_document_names_only_shop(app, shop_rows):
    response = served(app, '/c/goldart')
    assert_on_shop(response.data)
    document = json.loads(response.data)
    for field in ('id', 'inbox', 'outbox', 'followers', 'following', 'moderators', 'featured', 'attributedTo',
                  'url'):
        assert on_shop(document[field]), field
    assert document['id'] == document['url'] == f'{SHOP_BASE}/c/goldart'
    assert document['endpoints'] == {'sharedInbox': f'{SHOP_BASE}/inbox'}
    assert document['publicKey']['id'] == f'{SHOP_BASE}/c/goldart#main-key'
    assert document['publicKey']['owner'] == f'{SHOP_BASE}/c/goldart'
    assert document['icon']['url'] == f'{SHOP_BASE}/static/media/communities/sh/op/icon.webp'
    assert document['image']['url'] == f'{SHOP_BASE}/static/media/communities/sh/op/banner.webp'
    assert response.headers['Link'] == f'<{SHOP_BASE}/c/goldart>; rel="alternate"; type="text/html"'


@pytest.mark.parametrize('path', ['/c/goldart/outbox', '/c/goldart/followers', '/c/goldart/featured',
                                  '/c/goldart/moderators', '/c/goldart/following', '/u/goldie/outbox',
                                  '/u/goldie/followers', '/u/goldie/following'])
def test_a_shop_collection_names_only_shop(app, shop_rows, path):
    response = served(app, path)
    assert_on_shop(response.data)
    assert json.loads(response.data)['id'] == f'{SHOP_BASE}{path}'


def test_the_shops_instance_actor_is_the_shops(app, shop_rows, site_named_first):
    shop = shop_rows[0]
    response = served(app, '/actor')
    assert_on_shop(response.data)
    document = json.loads(response.data)
    assert document['id'] == f'{SHOP_BASE}/actor'
    assert document['preferredUsername'] == document['name'] == SHOP
    assert document['url'] == f'{SHOP_BASE}/about'
    assert document['inbox'] == f'{SHOP_BASE}/actor/inbox'
    assert document['outbox'] == f'{SHOP_BASE}/actor/outbox'
    assert document['endpoints'] == {'sharedInbox': f'{SHOP_BASE}/inbox'}
    assert document['publicKey'] == {'id': f'{SHOP_BASE}/actor#main-key', 'owner': f'{SHOP_BASE}/actor',
                                     'publicKeyPem': db.session.get(SiteDomain, shop.id).public_key}
    assert document['publicKey']['publicKeyPem'] and document['publicKey']['publicKeyPem'] != pem('SITE')


def test_the_shops_instance_actor_outbox_is_the_shops(app, shop_rows):
    response = served(app, '/actor/outbox')
    assert_on_shop(response.data)
    assert json.loads(response.data)['id'] == f'{SHOP_BASE}/actor/outbox'


def test_the_shops_site_outbox_is_the_shops(app, shop_rows):
    response = served(app, '/site_outbox')
    assert_on_shop(response.data)
    assert json.loads(response.data)['id'] == f'{SHOP_BASE}/site_outbox'


@pytest.mark.parametrize('first', [FIRST, SHOP])
def test_the_application_document_is_cached_per_host(app, shop_rows, site_named_first, real_cache, first):
    """With a working cache (conftest's NullCache stores nothing), whichever host is asked first, the other's copy
    is its own: the primary domain's never answers the shop, nor the shop's first."""
    second = SHOP if first == FIRST else FIRST
    copies = {host: served(app, '/', host=host).data for host in (first, second)}
    assert json.loads(copies[FIRST])['id'] == f'https://{FIRST}/' and json.loads(copies[SHOP])['id'] == f'{SHOP_BASE}/'
    assert_on_shop(copies[SHOP])
    assert served(app, '/', host=first).data == copies[first] and served(app, '/', host=second).data == copies[second]


def test_the_shops_application_document_is_the_shops(app, shop_rows, site_named_first):
    shop = shop_rows[0]
    first_first = served(app, '/', host=FIRST).data   # The primary domain's first, then the shop's (per-host cache: above)
    response = served(app, '/')
    assert_on_shop(response.data)
    document = json.loads(response.data)
    assert document['id'] == f'{SHOP_BASE}/'
    assert document['inbox'] == f'{SHOP_BASE}/inbox'
    assert document['outbox'] == f'{SHOP_BASE}/site_outbox'
    assert document['icon']['url'] == f'{SHOP_BASE}/static/images/piefed_logo_icon_t_75.png'
    assert document['summary'] == f'{SHOP} - Fixed for the golden copies'   # the site name is the domain's own
    assert document['publicKey'] == {'id': f'{SHOP_BASE}/#main-key', 'owner': f'{SHOP_BASE}/',
                                     'publicKeyPem': db.session.get(SiteDomain, shop.id).public_key}
    assert document['publicKey']['publicKeyPem']
    assert served(app, '/', host=FIRST).data == first_first   # and the shop's never answers the primary domain


@pytest.mark.parametrize('path', ['/actor', '/actor/outbox', '/', '/site_outbox'])
def test_the_onions_instance_actor_answers_no_other_server(app, path):
    client = app.test_client()
    a_session(client)
    assert onion_get(client, path, headers=AP).status_code == 404


def test_default_domains_feed_is_default_domains_and_unknown_to_the_shop(app, shop_rows):
    """A feed has no domain of its own: its owner is the primary domain (Task 1's owner_domain). Fetched through the
    shop it is another of our domains' object, so the shop answers the 404 of an unknown one (owner ruling, Task 3)."""
    assert json.loads(served(app, '/f/goldfeed', host=FIRST).data)['id'] == f'https://{FIRST}/f/goldfeed'
    assert app.test_client().get('/f/goldfeed', headers=AP, base_url=SHOP_BASE).status_code == 404


# --------------------------------------------------------------------------
# the Group Update a moderator's edit sends, from a Celery worker (no request)
# --------------------------------------------------------------------------

def test_the_group_update_names_the_shop(app, shop_rows, monkeypatch):
    shop, user, community = shop_rows
    user.private_key, user.public_key = a_keypair()
    community.private_key, community.public_key = a_keypair()
    peer = Instance(domain='peer.example', inbox='https://peer.example/inbox', software='lemmy')
    db.session.add(peer)
    db.session.flush()
    follower = make_user(peer, 'follower')
    db.session.add(CommunityMember(user_id=follower.id, community_id=community.id))
    db.session.commit()
    sent = []
    monkeypatch.setattr(groups_module, 'send_post_request', lambda inbox, body, *args: sent.append((inbox, body, args)))

    edit_community(False, user.id, community.id)

    [(inbox, announce, (_, key_id))] = sent
    assert inbox == 'https://peer.example/inbox'
    assert FIRST not in json.dumps(announce)
    assert key_id == f'{SHOP_BASE}/c/goldart#main-key'
    assert announce['id'].startswith(f'{SHOP_BASE}/activities/announce/')
    update, group = announce['object'], announce['object']['object']
    assert update['id'].startswith(f'{SHOP_BASE}/activities/update/')
    assert group['id'] == f'{SHOP_BASE}/c/goldart'
    assert group['endpoints'] == {'sharedInbox': f'{SHOP_BASE}/inbox'}
    assert group['icon']['url'] == f'{SHOP_BASE}/static/media/communities/sh/op/icon.webp'
    assert group['image']['url'] == f'{SHOP_BASE}/static/media/communities/sh/op/banner.webp'


def test_a_shop_moderators_edit_of_a_remote_group_is_sent_nowhere(app, shop_rows, monkeypatch):
    """A remote Group is its home server's: a moderator's edit of our copy is not federated (plan C3 ruling), so no
    domain of ours names it and its home never applies our possibly stale copy."""
    shop, user, _ = shop_rows
    user.private_key, user.public_key = a_keypair()
    peer = Instance(domain='peer.example', software='lemmy', inbox='https://peer.example/inbox')
    db.session.add(peer)
    db.session.flush()
    remote = Community(name='faraway', title='Far away', instance_id=peer.id, user_id=user.id,
                       ap_id='faraway@peer.example', ap_profile_id='https://peer.example/c/faraway',
                       ap_public_url='https://peer.example/c/faraway', ap_inbox_url='https://peer.example/c/faraway/inbox',
                       ap_outbox_url='https://peer.example/c/faraway/outbox',
                       ap_followers_url='https://peer.example/c/faraway/followers',
                       ap_featured_url='https://peer.example/c/faraway/featured',
                       ap_moderators_url='https://peer.example/c/faraway/moderators', ap_domain='peer.example')
    db.session.add(remote)
    db.session.flush()
    db.session.add(CommunityMember(user_id=user.id, community_id=remote.id, is_moderator=True))
    db.session.commit()
    sent = []
    monkeypatch.setattr(groups_module, 'send_post_request', lambda inbox, body, *args: sent.append((inbox, body, args)))

    edit_community(False, user.id, remote.id)

    assert sent == []


# --------------------------------------------------------------------------
# what the models fall back to when a local row has no stored URL
# --------------------------------------------------------------------------

def test_a_shop_rows_fallback_urls_are_the_shops(app, shop_rows):
    shop, user, community = shop_rows
    user.ap_profile_id = user.ap_public_url = None
    community.ap_profile_id = community.ap_public_url = None
    user.ap_domain = None
    db.session.commit()
    assert user.profile_id() == f'{SHOP_BASE}/u/goldie'
    assert user.public_url() == f'{SHOP_BASE}/u/goldie'
    assert user.instance_domain() == SHOP
    assert user.mention_tag() == f'@goldie@{SHOP}'
    assert community.profile_id() == f'{SHOP_BASE}/c/goldart'
    assert community.public_url() == f'{SHOP_BASE}/c/goldart'


def test_a_first_rows_fallback_urls_are_unchanged(app):
    user = User.query.filter_by(user_name='goldie', site_domain_id=primary_domain().id).one()
    user.ap_profile_id = user.ap_public_url = user.ap_domain = None
    community = Community.query.filter_by(name='goldart', site_domain_id=primary_domain().id).one()
    community.ap_profile_id = community.ap_public_url = None
    db.session.commit()
    server_url = app.config['SERVER_URL']
    assert (user.profile_id(), user.public_url()) == (f'{server_url}/u/goldie', f'{server_url}/u/goldie')
    assert (user.instance_domain(), user.mention_tag()) == (FIRST, f'@goldie@{FIRST}')
    assert (community.profile_id(), community.public_url()) == (f'{server_url}/c/goldart',
                                                                f'{server_url}/c/goldart')


# --------------------------------------------------------------------------
# creation paths
# --------------------------------------------------------------------------

def test_the_feed_bot_is_made_on_the_primary_domain(app):
    cli.register(app)
    result = app.test_cli_runner().invoke(args=['rss-feeds'])
    assert result.exception is None, result.exception
    bot = User.query.filter_by(user_name='feed_bot').one()
    base = app.config['SERVER_URL']
    assert (bot.ap_profile_id, bot.ap_public_url, bot.ap_inbox_url) == \
        (f'{base}/u/feed_bot', f'{base}/u/feed_bot', f'{base}/u/feed_bot/inbox')
    assert bot.site_domain_id == primary_domain().id


def test_the_cli_admin_is_made_on_the_primary_domain(app):
    cli.register(app)
    fake_db = MagicMock()
    fake_db.inspect.return_value.get_table_names.return_value = ['alembic_version']
    fake_db.session.execute.return_value.fetchone.return_value = ('UTF8',)
    answers = iter(['rootish', 'a@example.com', 'password123'])
    with patch('app.cli.db', fake_db), patch('builtins.input', lambda prompt='': next(answers)), \
            patch('app.cli.pwinput', lambda prompt='': next(answers)), \
            patch('app.cli.retrieve_block_list', return_value=''), \
            patch('app.cli.retrieve_peertube_block_list', return_value=''):
        result = app.test_cli_runner().invoke(args=['init-db', '--interactive', 'yes'], input='n\nn\nn\nn\nn\n')
    assert result.exception is None, result.exception
    [admin] = [call.args[0] for call in fake_db.session.add.call_args_list if isinstance(call.args[0], User)]
    base = app.config['SERVER_URL']
    assert (admin.ap_profile_id, admin.ap_public_url, admin.ap_inbox_url) == \
        (f'{base}/u/rootish', f'{base}/u/rootish', f'{base}/u/rootish/inbox')


def _logged_in(app, user):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


def test_dev_communities_are_made_on_their_creators_domain(app, shop_rows):
    shop, user, _ = shop_rows
    grant_permission(user, 'change instance settings')
    was = app.debug
    app.debug = True
    try:
        client = _logged_in(app, user)
        with patch('app.dev.routes.render_template', return_value='rendered'), \
                patch('app.dev.routes.RsaKeys.generate_keypair', return_value=a_keypair()):
            response = client.post('/dev/tools', data={'communities_submit': 'Go', 'csrf_token': csrf(app, client)})
    finally:
        app.debug = was
    assert response.status_code == 302
    made = Community.query.filter(Community.name.like('dev_Community_%')).all()
    assert len(made) == 30
    for community in made:
        assert community.ap_profile_id == f'{SHOP_BASE}/c/{community.name.lower()}'
        assert community.ap_public_url == f'{SHOP_BASE}/c/{community.name}'
        assert community.ap_followers_url == f'{SHOP_BASE}/c/{community.name.lower()}/followers'
        assert (community.ap_domain, community.site_domain_id, community.instance_id) == \
            (SHOP, shop.id, shop.instance_id)


def _an_admin(app):
    admin = User.query.filter_by(user_name='goldie', site_domain_id=primary_domain().id).one()
    grant_permissions(admin, *COMMUNITY_ADMINISTRATION)
    grant_permission(admin, 'change instance settings')
    g.admin_ids = [admin.id]
    return admin


def test_an_admin_rename_keeps_a_shop_community_on_the_shop(app, shop_rows):
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    community = shop_rows[2]
    client = _logged_in(app, _an_admin(app))
    data = {'csrf_token': csrf(app, client), 'url': 'renamed', 'title': 'Shop art', 'description': '', 'rules': '',
            'content_retention': -1, 'topic': -1, 'default_layout': '', 'posting_warning': '',
            'downvote_accept_mode': 0}
    response = client.post(f'/admin/community/{community.id}/edit', data=data)
    assert response.status_code == 302
    db.session.refresh(community)
    base = f'{SHOP_BASE}/c/renamed'
    assert (community.ap_profile_id, community.ap_public_url) == (base, base)
    assert (community.ap_followers_url, community.ap_featured_url, community.ap_moderators_url) == \
        (f'{base}/followers', f'{base}/featured', f'{base}/moderators')
    assert community.ap_domain == SHOP


def test_an_admin_move_makes_a_primary_domain_community(app):
    remote = Instance(domain='peer.example', software='lemmy')
    db.session.add(remote)
    db.session.flush()
    community = Community(name='moving', title='Moving', instance_id=remote.id, user_id=1, ap_id='moving@peer.example',
                          ap_profile_id='https://peer.example/c/moving', ap_domain='peer.example')
    db.session.add(community)
    db.session.commit()
    admin = _an_admin(app)
    client = _logged_in(app, admin)
    with patch('app.admin.routes.RsaKeys.generate_keypair', return_value=a_keypair()):
        response = client.post(f'/admin/community/{community.id}/move/{admin.id}',
                               data={'csrf_token': csrf(app, client), 'new_url': 'moved', 'new_owner': 'y'})
    assert response.status_code == 302
    db.session.refresh(community)
    base = f"{app.config['SERVER_URL']}/c/moved"
    assert (community.ap_profile_id, community.ap_public_url, community.ap_followers_url) == \
        (base, base, f'{base}/followers')
    assert (community.ap_domain, community.site_domain_id) == (FIRST, primary_domain().id)
