"""A domain's "this server" (Local) feeds list its own communities and people, or those of every hosted domain when its
`local_feed_all_domains` setting is on. A domain with a blank setting takes the default domain's. Another local-only
domain is never included, because it is invisible off its own domain.

The scene is that of tests/test_per_domain_local_filter.py (the primary domain's community, the onion's and a remote
one) with a second federating domain, shop.example, added.
"""
import re
from types import SimpleNamespace

import pytest
from flask import current_app, g

import app.storefront as storefront
from app import db
from app.constants import COMMUNITY_KIND_MICROBLOGS, POST_TYPE_VIDEO
from app.main.routes import home_feed_source
from app.mastodon.timelines import _local_communities
from app.models import Community, Post, SiteDomain, default_config
from app.reads import timeline, tube
from app.utils import get_deduped_post_ids
from tests.factories import make_community, make_post
from tests.test_local_only_invisible import _post, _reply
from tests import test_per_domain_local_filter as per_domain
from tests.test_per_domain_local_filter import _api, _visit

scene = per_domain.scene  # the fixture, which pytest finds by this name

pytestmark = pytest.mark.usefixtures('site')

SHOP = 'shop.example'
TITLES = re.compile(r'(?:CLEAR|ONION|REMOTE|SHOP)POST')


@pytest.fixture
def shop(app, scene):
    """`scene` with a second federating domain, its account `shopper` and its community `shopfront`, which holds a post
    titled SHOPPOST and one reply.
    """
    row = SiteDomain(domain=SHOP, scheme='https', federates=True)
    db.session.add(row)
    db.session.commit()
    storefront.clear_domain_cache()
    info = storefront.domain_for_host(SHOP)
    assert info.instance_id not in (1, storefront.domain_by_id(scene.world.onion.id).instance_id)
    shopper = scene.world.bob  # moved here from the primary domain
    shopper.site_domain_id, shopper.instance_id = row.id, info.instance_id
    shopfront = make_community('shopfront', host=SHOP)
    shopfront.user_id = scene.world.alice.id
    shopfront.site_domain_id, shopfront.instance_id = row.id, info.instance_id
    post = _post(app, shopfront, shopper)
    post.title, post.instance_id = 'SHOPPOST', info.instance_id
    reply = _reply(app, post, shopper)
    reply.instance_id = info.instance_id
    db.session.commit()
    return SimpleNamespace(row=row, info=info, shopper=shopper, community=shopfront, post=post, reply=reply)


def widen(on: bool, row: SiteDomain | None = None) -> None:
    """Set `local_feed_all_domains` on the default domain, or on the domain of `row`."""
    (row.config() if row is not None else default_config()).local_feed_all_domains = on
    db.session.commit()  # the commit clears each domain's cached configuration


def _titles(response) -> set:
    """Which of the scene's posts a page shows."""
    assert response.status_code == 200, response.status_code
    return set(TITLES.findall(response.get_data(as_text=True)))


def _visit_shop(app, path, user=None, **kwargs):
    """Get `path` from the second domain, signed in as `user` if one is given."""
    client = app.test_client()
    if user is not None:
        with client.session_transaction(base_url=f'https://{SHOP}') as session:
            session['_user_id'] = str(user.id)
            session['_fresh'] = True
    return client.get(path, base_url=f'https://{SHOP}', **kwargs)


class _on:
    """A request on storefront `info`, until `pop`. `g` belongs to the test's app context and outlives the request, so
    `pop` takes the storefront off it again.
    """

    def __init__(self, info):
        self.context = current_app.test_request_context('/')
        self.context.push()
        g.storefront = info

    def pop(self):
        g.pop('storefront', None)
        self.context.pop()


def test_the_default_domain_starts_narrow(app, shop):
    assert default_config().local_feed_all_domains is False
    with current_app.test_request_context('/'):
        assert storefront.local_feed_domains() == (storefront.primary_domain(),)
        assert storefront.local_feed_instance_ids() == (1,)


def test_widened_the_primary_domain_takes_in_the_sister_but_never_the_onion(app, shop):
    widen(True)
    context = _on(storefront.primary_domain())
    try:
        domains = storefront.local_feed_domains()
        assert domains[0] == storefront.primary_domain()
        assert {row.domain for row in domains} == {app.config['SERVER_NAME'], SHOP}
        assert storefront.local_feed_instance_ids() == tuple(sorted((1, shop.info.instance_id)))
    finally:
        context.pop()


def test_a_sister_inherits_the_default_domains_setting_and_may_set_its_own(app, shop):
    widen(True)
    context = _on(shop.info)
    try:
        assert [row.domain for row in storefront.local_feed_domains()] == [SHOP, app.config['SERVER_NAME']]
    finally:
        context.pop()
    widen(False, shop.row)  # its own False is not "inherit"
    context = _on(shop.info)
    try:
        assert storefront.local_feed_domains() == (shop.info,)
    finally:
        context.pop()
    widen(False)
    widen(True, shop.row)
    context = _on(shop.info)
    try:
        assert len(storefront.local_feed_domains()) == 2
    finally:
        context.pop()
    with current_app.test_request_context('/'):
        assert storefront.local_feed_domains() == (storefront.primary_domain(),)


def test_widened_the_onion_shows_its_own_and_the_clearnet_domains(app, shop):
    widen(True)
    onion = storefront.domain_for_host('abc.onion')
    context = _on(onion)
    try:
        assert {row.domain for row in storefront.local_feed_domains()} == \
            {'abc.onion', app.config['SERVER_NAME'], SHOP}
    finally:
        context.pop()


def test_another_local_only_domain_stays_out_of_a_local_only_domains_feeds(app, shop):
    db.session.add(SiteDomain(domain='def.onion', scheme='http', federates=False))
    db.session.commit()
    storefront.clear_domain_cache()
    widen(True)
    context = _on(storefront.domain_for_host('abc.onion'))
    try:
        assert 'def.onion' not in {row.domain for row in storefront.local_feed_domains()}
    finally:
        context.pop()


def test_the_sql_names_each_domain_and_the_primary_domains_unstamped_rows(monkeypatch):
    default = SimpleNamespace(id=7, is_primary=True, instance_id=1)
    sister = SimpleNamespace(id=9, is_primary=False, instance_id=4)
    synthesised = SimpleNamespace(id=None, is_primary=True, instance_id=1)
    cases = (((default, sister), '(c.site_domain_id IN (7, 9) OR c.site_domain_id IS NULL)', 'c.instance_id IN (1, 4)'),
             ((sister,), '(c.site_domain_id IN (9))', 'c.instance_id IN (4)'),
             ((synthesised,), '(c.site_domain_id IS NULL)', 'c.instance_id IN (1)'),
             ((sister, synthesised), '(c.site_domain_id IN (9) OR c.site_domain_id IS NULL)',
              'c.instance_id IN (1, 4)'))
    for domains, sql, instances in cases:
        monkeypatch.setattr(storefront, 'local_feed_domains', lambda domains=domains: domains)
        assert storefront.local_feed_sql() == sql
        assert storefront.local_feed_instances_sql() == instances
    assert storefront.local_feed_sql('x').startswith('(x.site_domain_id')
    assert storefront.local_feed_instances_sql('x') == 'x.instance_id IN (1, 4)'


def _local_post_ids(info):
    context = _on(info)
    try:
        ids, sql = home_feed_source('local')
        return set(get_deduped_post_ids('', ids, 'new', community_sql=sql))
    finally:
        context.pop()


def test_the_home_local_source_follows_the_setting(app, scene, shop):
    default = storefront.primary_domain()
    assert _local_post_ids(default) == {scene.posts.clear.id}
    assert _local_post_ids(shop.info) == {shop.post.id}
    widen(True)
    assert _local_post_ids(default) == {scene.posts.clear.id, shop.post.id}
    assert _local_post_ids(shop.info) == {scene.posts.clear.id, shop.post.id}


def test_the_home_local_page_follows_the_setting(app, scene, shop):
    assert _titles(_visit(app, '/home/new/local', user=scene.world.alice)) == {'CLEARPOST'}
    assert _titles(_visit_shop(app, '/home/new/local')) == {'SHOPPOST'}
    widen(True)
    assert _titles(_visit(app, '/home/new/local', user=scene.world.alice)) == {'CLEARPOST', 'SHOPPOST'}
    assert _titles(_visit(app, '/home/new/local')) == {'CLEARPOST', 'SHOPPOST'}
    assert _titles(_visit_shop(app, '/home/new/local')) == {'CLEARPOST', 'SHOPPOST'}
    assert _titles(_visit(app, '/home/new/local', onion=True, user=scene.world.onionite)) == \
        {'CLEARPOST', 'ONIONPOST', 'SHOPPOST'}


def test_a_widened_feed_still_leaves_a_private_community_to_its_members(app, scene, shop):
    shop.community.private = True
    db.session.commit()
    widen(True)
    assert _titles(_visit(app, '/home/new/local')) == {'CLEARPOST'}


def test_the_local_rss_feed_and_its_etag_follow_the_setting(app, scene, shop):
    narrow = _visit(app, '/index/feed/local?token=alice-rss-token')
    assert _titles(narrow) == {'CLEARPOST'}
    widen(True)
    wide = _visit(app, '/index/feed/local?token=alice-rss-token', headers={'If-None-Match': narrow.headers['ETag']})
    assert wide.status_code == 200  # not a 304, though no content is new
    assert _titles(wide) == {'CLEARPOST', 'SHOPPOST'}
    assert _visit(app, '/index/feed/local?token=alice-rss-token',
                  headers={'If-None-Match': wide.headers['ETag']}).status_code == 304


@pytest.mark.parametrize('path', ['post/list', 'post/list2'])
def test_the_api_local_post_list_follows_the_setting(app, scene, shop, path):
    def titles():
        return {item['post']['title'] for item in
                _api(app, path, scene.world.alice, type_='Local', sort='New').json['posts']}
    assert titles() == {'CLEARPOST'}
    widen(True)
    assert titles() == {'CLEARPOST', 'SHOPPOST'}


def test_the_api_local_comment_list_follows_the_setting(app, scene, shop):
    def ids():
        return {item['comment']['id'] for item in
                _api(app, 'comment/list', scene.world.alice, type_='Local').json['comments']}
    assert ids() == {scene.replies.clear.id}
    widen(True)
    assert ids() == {scene.replies.clear.id, shop.reply.id}


def test_the_mastodon_local_timeline_follows_the_setting(app, scene, shop):
    def titles(info):
        context = _on(info)
        try:
            posts = Post.query.join(Community, Community.id == Post.community_id)
            return {post.title for post in _local_communities(posts)}
        finally:
            context.pop()
    assert titles(storefront.primary_domain()) == {'CLEARPOST'}
    widen(True)
    assert titles(storefront.primary_domain()) == {'CLEARPOST', 'SHOPPOST'}


def test_the_microblog_local_timeline_follows_the_setting(app, scene, shop):
    microblogs = make_community('microblogs', kind=COMMUNITY_KIND_MICROBLOGS, host=app.config['SERVER_NAME'])
    notes = {}
    for key, author, instance_id in (('clear', scene.world.alice, 1), ('shop', shop.shopper, shop.info.instance_id),
                                     ('onion', scene.world.onionite, scene.world.onionite.instance_id)):
        note = make_post(microblogs, author, f"{app.config['SERVER_URL']}/post/note-{key}", title='')
        note.microblog, note.instance_id = True, instance_id
        notes[key] = note
    db.session.commit()

    def listed(info):
        context = _on(info)
        try:
            return {entry.row_id for entry in timeline.local(None).entries}
        finally:
            context.pop()
    default = storefront.primary_domain()
    assert listed(default) == {notes['clear'].id}
    assert listed(shop.info) == {notes['shop'].id}
    widen(True)
    assert listed(default) == {notes['clear'].id, notes['shop'].id}


def _videos(app, scene, shop):
    """Make the scene's posts videos that Tube mode and the PeerTube API list."""
    for post in (scene.posts.clear, shop.post, scene.posts.remote):
        post.type, post.url = POST_TYPE_VIDEO, f'https://files.example/{post.id}.webm'
    for community in (scene.world.clearnet, shop.community, scene.remote):
        community.show_all = True
    db.session.commit()


def test_the_tube_local_kiosk_follows_the_setting(app, scene, shop):
    _videos(app, scene, shop)

    def titles():
        context = _on(storefront.primary_domain())
        try:
            return {post.title for post in tube.kiosk(None, 'local').items}
        finally:
            context.pop()
    assert titles() == {'CLEARPOST'}
    widen(True)
    assert titles() == {'CLEARPOST', 'SHOPPOST'}


def test_the_peertube_local_videos_follow_the_setting(app, scene, shop):
    _videos(app, scene, shop)

    def ids():
        response = app.test_client().get('/api/v1/videos', query_string={'isLocal': 'true', 'sort': '-publishedAt'})
        assert response.status_code == 200, response.get_data(as_text=True)
        return {item['id'] for item in response.get_json()['data']}
    assert ids() == {scene.posts.clear.id}
    widen(True)
    assert ids() == {scene.posts.clear.id, shop.post.id}
