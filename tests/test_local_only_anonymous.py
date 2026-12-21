"""Only logged-in users see local-only content (plan B task 9, spec §3.4).

With `private_instance` off, anonymous visitors reach the web pages, RSS, the sitemap, link previews and the alpha
API. Each leaves local-only posts and comments out: one asked for by its own URL is 404 as if it did not exist, and a
list omits it. A logged-in user sees it everywhere, and an RSS reader with a member's `?token=` sees it in feeds.
"""
import glob
import json
import os
import re
from datetime import timedelta
from types import SimpleNamespace

import pytest
from cachelib import SimpleCache
from flask import abort, g
from flask_login import current_user
from sqlalchemy import event
from werkzeug.exceptions import NotFound

import app.local_only as local_only
from app import cache, db
from app.nntp.nntpserver import NNTPArticleNotFound
from app.nntp.server import CommunityArticleIndex, IndexArticleDict, PieFedNNTPServer, _make_message_id, _tl
from app.constants import COMMUNITY_KIND_MICROBLOGS, POST_TYPE_EVENT
from app.models import Community, CommunityMember, Event, Feed, ModLog, Post, PostBoost, PostReply, ServerViewMember, \
    Site, Tag, Topic, UserBlock, UserFollower, utcnow
import app.post.util as post_util
from app.post.util import convert_archived_replies_to_tree
from app.shared.archive import archive_post
from app.utils import as_rss_reader, get_deduped_post_ids, rss_token_user
from app.visibility import RestrictedReply, can_view, mark_restricted
from tests.conftest import forget_login
from tests.factories import bearer, make_community, make_domain, make_feed_item, make_instance, make_local_feed, \
    make_user
from tests.test_community_lifecycle import login
from tests.test_local_only_invisible import _post, _reply
from tests.two_domains import onion_request

pytestmark = pytest.mark.usefixtures('site')

HTML = {'Accept': 'text/html'}


def _content(post_or_reply, text):
    if isinstance(post_or_reply, Post):
        post_or_reply.title = text
    post_or_reply.visibility = 'public'
    post_or_reply.body = f'{text} body'
    post_or_reply.body_html = f'<p>{text} body</p>'


@pytest.fixture
def scene(app, local_only_invisible_world, monkeypatch):
    """On a public instance: the primary domain's `clearnet` community, in a topic and a public feed, holding a public post
    and a local-only one (same tag, same link domain), and on the public post an ordinary reply and a local-only one.
    alice has an RSS token."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the post page renders form.csrf_token()
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    site = db.session.get(Site, 1)
    site.private_instance = False
    topic = Topic(name='Things', machine_name='things')
    db.session.add(topic)
    tag = Tag(name='lotag', display_as='lotag')
    shared_tag = Tag(name='xtag', display_as='xtag')
    hidden_tag = Tag(name='hiddentag', display_as='hiddentag')
    db.session.add_all([tag, shared_tag, hidden_tag])
    domain = make_domain('example.com')
    db.session.commit()
    local_only_invisible_world.clearnet.topic_id = topic.id
    local_only_invisible_world.clearnet.show_all = local_only_invisible_world.clearnet.show_popular = True
    feed = make_local_feed('lofeed', public=True)
    feed.user_id = local_only_invisible_world.alice.id
    make_feed_item(feed, local_only_invisible_world.clearnet)
    local_only_invisible_world.alice.rss_token = 'alice-rss-token'
    local_only_invisible_world.alice.ap_profile_id = f"{app.config['SERVER_URL']}/u/alice"   # what /u/alice/feed looks the account up by
    public = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice)
    hidden = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.alice, local_only=True)
    for post, text in ((public, 'PUBLICPOST'), (hidden, 'HIDDENPOST')):
        _content(post, text)
        post.url = f'https://example.com/{text.lower()}'
        post.domain_id = domain.id
        post.tags.extend([tag, shared_tag])
        post.indexable = True
    hidden.tags.append(hidden_tag)
    ordinary = _reply(app, public, local_only_invisible_world.alice)
    hidden_reply = _reply(app, public, local_only_invisible_world.alice, local_only=True)
    _content(ordinary, 'PUBLICREPLY')
    _content(hidden_reply, 'HIDDENREPLY')
    for reply in (ordinary, hidden_reply):
        reply.path = [0, reply.id]   # the factory leaves path empty; new_reply sets it
    public.reply_count = 2
    db.session.commit()
    g.admin_ids = []
    return SimpleNamespace(world=local_only_invisible_world, public=public, hidden=hidden, ordinary=ordinary, hidden_reply=hidden_reply,
                           domain=domain, alice=local_only_invisible_world.alice)


def _client(app):
    forget_login()
    return app.test_client()


def _anon(app, path, **kwargs):
    return _client(app).get(path, headers=HTML, **kwargs)


def _member(app, user, path):
    client = _client(app)
    login(client, user)
    return client.get(path, headers=HTML)


def _text(response):
    return response.get_data(as_text=True)


# One item, asked for by its own URL

def test_an_anonymous_visitor_gets_404_for_a_local_only_post_page(app, scene):
    assert _anon(app, f'/post/{scene.hidden.id}').status_code == 404
    response = _member(app, scene.alice, f'/post/{scene.hidden.id}')
    assert response.status_code == 200
    assert 'HIDDENPOST' in _text(response)
    assert _anon(app, f'/post/{scene.public.id}').status_code == 200


@pytest.mark.parametrize('suffix', ['embed', 'embed_code', 'oembed', 'cross_posts', 'options_menu', 'share_mastodon',
                                    'lazy_replies/abc'])
def test_the_embeds_and_fragments_of_a_local_only_post_are_404(app, scene, suffix):
    scene.hidden.cross_posts = [scene.public.id]
    db.session.commit()
    assert _anon(app, f'/post/{scene.hidden.id}/{suffix}').status_code == 404
    assert _member(app, scene.alice, f'/post/{scene.hidden.id}/{suffix}').status_code == 200


def test_oembed_of_a_public_post_still_answers(app, scene):
    response = _anon(app, f'/post/{scene.public.id}/oembed')
    assert response.status_code == 200
    assert response.json['title'] == 'PUBLICPOST'


def test_an_anonymous_visitor_gets_404_for_a_local_only_comment_permalink(app, scene):
    for path in (f'/post/{scene.public.id}/comment/{scene.hidden_reply.id}', f'/comment/{scene.hidden_reply.id}'):
        assert _anon(app, path).status_code == 404, path
        response = _member(app, scene.alice, path)
        assert response.status_code == 200, path
        assert 'HIDDENREPLY' in _text(response), path
    client = _client(app)
    assert client.post(f'/post/{scene.public.id}/comment/{scene.hidden_reply.id}/ajax/abc').status_code == 404
    options = f'/post/{scene.public.id}/comment/{scene.hidden_reply.id}/options_menu'
    assert _anon(app, options).status_code == 404
    assert _member(app, scene.alice, options).status_code == 200
    response = _anon(app, f'/post/{scene.public.id}/comment/{scene.ordinary.id}')
    assert response.status_code == 200
    assert 'PUBLICREPLY' in _text(response)


def test_a_public_posts_thread_omits_local_only_replies_for_an_anonymous_visitor(app, scene):
    page = _text(_anon(app, f'/post/{scene.public.id}'))
    assert 'PUBLICREPLY' in page
    assert 'HIDDENREPLY' not in page
    page = _text(_anon(app, f'/post/{scene.public.id}/lazy_replies/abc'))
    assert 'PUBLICREPLY' in page and 'HIDDENREPLY' not in page
    assert 'HIDDENREPLY' in _text(_member(app, scene.alice, f'/post/{scene.public.id}'))


def test_a_public_posts_cross_posts_omit_a_local_only_one(app, scene):
    scene.public.cross_posts = [scene.hidden.id]
    db.session.commit()
    assert f'/post/{scene.hidden.id}' not in _text(_anon(app, f'/post/{scene.public.id}/cross_posts'))
    assert f'/post/{scene.hidden.id}' in _text(_member(app, scene.alice, f'/post/{scene.public.id}/cross_posts'))
    assert 'HIDDENREPLY' not in _text(_anon(app, f'/post/{scene.public.id}'))


def test_a_public_posts_link_preview_tags_are_unchanged(app, scene):
    page = _text(_anon(app, f'/post/{scene.public.id}'))
    # Under search engines' 25 characters, the body follows what the post is and where (app/page_meta.py)
    assert re.search(r'<meta name="description" content="PUBLICPOST, a post in [^"]* PUBLICPOST body" />', page)
    assert f'/post/{scene.public.id}/oembed' in page
    assert 'rel="alternate" type="application/activity+json"' in page


def test_a_local_only_post_page_offers_no_oembed_or_activitypub_alternate(app, scene):
    page = _text(_member(app, scene.alice, f'/post/{scene.hidden.id}'))
    assert f'/post/{scene.hidden.id}/oembed' not in page
    assert 'rel="alternate" type="application/activity+json"' not in page


# Lists

@pytest.mark.parametrize('path', ['/home/new/all', '/c/clearnet', '/c/clearnet?content_type=comments', '/u/alice',
                                  '/tag/lotag', '/tags/posts/{tag}', '/d/{domain}', '/topic/things',
                                  '/topic/things?content_type=comments', '/f/lofeed', '/instance/{server}/posts'])
def test_anonymous_listings_omit_local_only_content(app, scene, path):
    tag_id = db.session.query(Tag.id).filter_by(name='lotag').scalar()
    path = path.format(tag=tag_id, domain=scene.domain.id, server=app.config['SERVER_NAME'])
    anonymous = _anon(app, path)
    assert anonymous.status_code == 200, path
    member = _member(app, scene.alice, path)
    assert member.status_code == 200, path
    hidden, shown = ('HIDDENREPLY', 'PUBLICREPLY') if 'comments' in path or path == '/u/alice' else \
        ('HIDDENPOST', 'PUBLICPOST')
    assert shown in _text(anonymous), path
    assert hidden not in _text(anonymous), path
    assert hidden in _text(member), path
    if path == '/u/alice':
        assert 'HIDDENPOST' not in _text(anonymous) and 'HIDDENPOST' in _text(member)


@pytest.mark.parametrize('path', ['/home/new/all', '/c/clearnet', '/u/alice', '/tag/lotag',
                                  '/search?q=body&search_for=posts'])
def test_an_rss_token_does_not_unlock_an_html_list(app, scene, path):
    response = _anon(app, f"{path}{'&' if '?' in path else '?'}token=alice-rss-token")
    assert response.status_code == 200, path
    assert 'HIDDENPOST' not in _text(response), path


def _cloud(response):
    page = _text(response)
    tags = {tag['text']: tag for tag in json.loads(re.search(r'var tags = (.*?);\n', page).group(1))}
    relationships = json.loads(re.search(r'var tagRelationships = (.*?);\n', page).group(1))
    return tags, relationships


def test_the_tag_cloud_leaves_local_only_posts_out_for_an_anonymous_visitor(app, scene):
    path = f'/tags/cloud/community/{scene.world.clearnet.id}'
    tags, relationships = _cloud(_anon(app, path))
    assert 'hiddentag' not in tags
    assert tags['lotag']['numPosts'] == 1
    assert relationships[str(tags['lotag']['id'])] == {str(tags['xtag']['id']): 1}
    tags, relationships = _cloud(_member(app, scene.alice, path))
    assert 'hiddentag' in tags and tags['lotag']['numPosts'] == 2
    assert relationships[str(tags['lotag']['id'])][str(tags['xtag']['id'])] == 2


@pytest.mark.parametrize('path', ['/home/new/all', '/c/clearnet'])
def test_upcoming_events_name_no_local_only_event_to_an_anonymous_visitor(app, scene, path, monkeypatch):
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())   # the home sidebar is memoized
    soon = utcnow() + timedelta(days=1)
    for post in (scene.public, scene.hidden):
        post.type = POST_TYPE_EVENT
        db.session.add(Event(post_id=post.id, start=soon, end=soon))
    scene.hidden.title = 'HIDDENEVENT'   # the listing shows only HIDDENPOST's teaser, never this title
    db.session.commit()
    assert 'HIDDENEVENT' in _text(_member(app, scene.alice, path))
    assert 'HIDDENEVENT' not in _text(_anon(app, path))


def test_the_share_page_names_no_community_for_a_link_only_a_local_only_post_carries(app, scene):
    path = '/share?url=https://example.com/hiddenpost'
    assert 'already been shared' not in _text(_anon(app, path))
    assert 'already been shared' in _text(_member(app, scene.alice, path))
    assert 'already been shared' in _text(_anon(app, '/share?url=https://example.com/publicpost'))


def test_the_overview_of_a_profile_omits_local_only_content(app, scene):
    anonymous = _text(_anon(app, '/u/alice?overview_page=1'))
    assert 'HIDDENPOST' not in anonymous and 'HIDDENREPLY' not in anonymous
    assert 'PUBLICPOST' in anonymous


def test_search_omits_local_only_content(app, scene):
    for search_for, hidden in (('posts', 'HIDDENPOST'), ('comments', 'HIDDENREPLY')):
        path = f'/search?q=body&search_for={search_for}'
        assert hidden not in _text(_anon(app, path)), search_for
        assert hidden in _text(_member(app, scene.alice, path)), search_for


def test_an_instance_sticky_local_only_post_is_not_on_the_anonymous_home_page(app, scene):
    scene.hidden.instance_sticky = True
    db.session.commit()
    assert 'HIDDENPOST' not in _text(_anon(app, '/home/hot/all'))
    assert 'HIDDENPOST' in _text(_member(app, scene.alice, '/home/hot/all'))


def test_the_modlog_names_no_local_only_post_to_an_anonymous_visitor(app, scene):
    db.session.add_all([ModLog(user_id=scene.alice.id, community_id=scene.world.clearnet.id, type='mod',
                               action='lock_post', post_id=post.id, link_text=post.title, public=True,
                               link=f'post/{post.id}') for post in (scene.public, scene.hidden)])
    db.session.add(ModLog(user_id=scene.alice.id, community_id=scene.world.clearnet.id, type='mod',
                          action='delete_post_reply', reply_id=scene.hidden_reply.id, link_text='HIDDENREPLY',
                          public=True))
    db.session.commit()
    anonymous = _text(_anon(app, '/modlog'))
    assert 'PUBLICPOST' in anonymous
    assert 'HIDDENPOST' not in anonymous and 'HIDDENREPLY' not in anonymous
    member = _text(_member(app, scene.alice, '/modlog'))
    assert 'HIDDENPOST' in member and 'HIDDENREPLY' in member


def _ids(value, keys=('post_id', 'comment_id', 'id')):
    if isinstance(value, dict):
        return {item for key, inner in value.items()
                for item in ([(key, inner)] if key in keys else []) + list(_ids(inner, keys))}
    if isinstance(value, list):
        return {item for inner in value for item in _ids(inner, keys)}
    return set()


def test_the_api_modlog_leaves_entries_about_local_only_content_out_for_an_anonymous_caller(app, scene):
    db.session.add_all([ModLog(user_id=scene.alice.id, community_id=scene.world.clearnet.id, type='mod',
                               action='lock_post', post_id=post.id, link_text=post.title, public=True)
                        for post in (scene.public, scene.hidden)])
    db.session.add(ModLog(user_id=scene.alice.id, community_id=scene.world.clearnet.id, type='mod',
                          action='delete_post_reply', reply_id=scene.hidden_reply.id, reason='HIDDENREASON',
                          public=True))
    db.session.commit()
    anonymous = _api(app, 'modlog')
    assert anonymous.status_code == 200
    ids = _ids(anonymous.json)
    assert ('post_id', scene.public.id) in ids
    assert ('post_id', scene.hidden.id) not in ids and ('comment_id', scene.hidden_reply.id) not in ids
    assert 'HIDDENREASON' not in anonymous.get_data(as_text=True)
    member = _api(app, 'modlog', scene.alice)
    assert {('post_id', scene.hidden.id), ('comment_id', scene.hidden_reply.id)} <= _ids(member.json)


# RSS: anonymous readers never, a member's token always

RSS_PATHS = ['/index/feed/all', '/community/clearnet/feed', '/u/alice/feed', '/tag/lotag/feed', '/d/{domain}/feed',
             '/topic/things.rss', '/f/lofeed.rss']


@pytest.mark.parametrize('path', RSS_PATHS)
def test_rss_without_a_token_omits_local_only_posts_and_with_one_includes_them(app, scene, path):
    path = path.format(domain=scene.domain.id)
    anonymous = _client(app).get(path)
    assert anonymous.status_code == 200, path
    assert 'PUBLICPOST' in _text(anonymous), path
    assert 'HIDDENPOST' not in _text(anonymous), path
    with_token = _client(app).get(path, query_string={'token': 'alice-rss-token'})
    assert with_token.status_code == 200, path
    assert 'HIDDENPOST' in _text(with_token), path
    wrong_token = _client(app).get(path, query_string={'token': 'not-a-token'})
    assert 'HIDDENPOST' not in _text(wrong_token), path


@pytest.mark.parametrize('path', RSS_PATHS)
def test_a_logged_in_session_does_not_unlock_rss(app, scene, path):
    path = path.format(domain=scene.domain.id)
    response = _member(app, scene.alice, path)
    assert response.status_code == 200, path
    assert 'PUBLICPOST' in _text(response) and 'HIDDENPOST' not in _text(response), path


@pytest.mark.parametrize('path', ['/community/clearnet/feed', '/u/alice/feed', '/topic/things.rss'])
def test_a_cached_feed_read_by_a_logged_in_reader_is_not_replayed_to_an_anonymous_one(app, scene, path,
                                                                                     monkeypatch):
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    assert _member(app, scene.alice, path).status_code == 200
    assert 'HIDDENPOST' not in _text(_client(app).get(path))


@pytest.mark.parametrize('path', ['/community/clearnet/feed', '/u/alice/feed', '/topic/things.rss'])
def test_a_cached_feed_read_with_a_token_is_not_replayed_to_an_anonymous_reader(app, scene, path, monkeypatch):
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    assert 'HIDDENPOST' in _text(_client(app).get(path, query_string={'token': 'alice-rss-token'}))
    assert 'HIDDENPOST' not in _text(_client(app).get(path))


@pytest.fixture
def filtering_reader(app, scene):
    """alice blocks bob, sees NSFW and is a member of a private community in the topic: bob's post, an NSFW post and
    the private community's post are what her own view of a feed changes."""
    world = scene.world
    privy = make_community('privy', host=app.config['SERVER_NAME'])
    privy.private = True
    privy.topic_id = world.clearnet.topic_id
    db.session.add(CommunityMember(user_id=world.alice.id, community_id=privy.id))
    for text, community, author in (('BOBPOST', world.clearnet, world.bob), ('NSFWPOST', world.clearnet, world.alice),
                                    ('PRIVATEPOST', privy, world.alice)):
        post = _post(app, community, author)
        _content(post, text)
        post.nsfw = text == 'NSFWPOST'
    db.session.add(UserBlock(blocker_id=world.alice.id, blocked_id=world.bob.id))
    world.alice.hide_nsfw = 0
    db.session.commit()
    return scene


@pytest.mark.parametrize('path', ['/community/clearnet/feed', '/u/alice/feed', '/topic/things.rss'])
def test_a_cached_feed_is_built_for_an_anonymous_reader_whoever_has_a_session(app, filtering_reader, path,
                                                                             monkeypatch):
    """A cached feed's key holds the query string, not the session: a member's session must not shape what the next
    anonymous reader of the same URL is given."""
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    _member(app, filtering_reader.alice, path)
    replayed = _titles(_client(app).get(path))
    cache.clear()
    assert replayed == _titles(_client(app).get(path)), path
    assert 'PUBLICPOST' in replayed and 'PRIVATEPOST' not in replayed, path


def _titles(response):
    """The test posts a feed lists."""
    return set(re.findall(r'<title>([A-Z]+POST)</title>', _text(response)))


def test_a_cached_feed_read_with_a_token_is_built_for_the_token_user(app, filtering_reader, monkeypatch):
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    assert _titles(_client(app).get('/topic/things.rss', query_string={'token': 'alice-rss-token'})) == {
        'PUBLICPOST', 'HIDDENPOST', 'NSFWPOST'}   # her block applies; the private community stays out of a topic
    assert _titles(_client(app).get('/topic/things.rss')) == {'PUBLICPOST', 'BOBPOST'}


@pytest.fixture
def every_feed_reader(app, filtering_reader):
    """filtering_reader, plus a bot's post (alice does not ignore bots), every clearnet post on the tag and the link
    domain the uncached feeds list by, and a private feed of alice's."""
    world = filtering_reader.world
    bot = _post(app, world.clearnet, world.alice)
    _content(bot, 'BOTPOST')
    bot.from_bot = True
    db.session.commit()
    tag = Tag.query.filter_by(name='lotag').one()
    for post in Post.query.filter(Post.community_id == world.clearnet.id, Post.title.in_(
            ('BOBPOST', 'NSFWPOST', 'BOTPOST'))):
        post.tags.append(tag)
        post.url = f'https://example.com/{post.title.lower()}'
        post.domain_id = filtering_reader.domain.id
    private_feed = make_local_feed('privfeed', public=False)
    private_feed.user_id = world.alice.id
    make_feed_item(private_feed, world.clearnet)
    db.session.commit()
    return filtering_reader


# Every RSS view, cached or not, and what alice's ?token= changes in it: (listed, left out). 404 for an unreadable feed.
TOKEN_VIEWS = {
    '/index/feed/all': ({'PUBLICPOST', 'HIDDENPOST', 'NSFWPOST', 'BOTPOST'}, {'BOBPOST'}),
    '/f/lofeed.rss': ({'PUBLICPOST', 'HIDDENPOST', 'NSFWPOST', 'BOTPOST'}, {'BOBPOST'}),
    '/tag/lotag/feed': ({'HIDDENPOST', 'BOTPOST'}, set()),
    '/d/{domain}/feed': ({'HIDDENPOST'}, {'BOTPOST'}),
    '/f/privfeed.rss': ({'PUBLICPOST', 'HIDDENPOST', 'NSFWPOST', 'BOTPOST'}, {'BOBPOST'}),
}


@pytest.mark.parametrize('path', list(TOKEN_VIEWS) + ['/community/clearnet/feed', '/u/alice/feed',
                                                     '/topic/things.rss'])
def test_every_rss_view_reads_a_session_with_no_token_as_an_anonymous_reader(app, every_feed_reader, path):
    """No session block, NSFW or bot setting, private feed or local-only post shapes an RSS body: feed URLs are
    handed to readers that present no session, and a shared cache keeps what one reader was given."""
    path = path.format(domain=every_feed_reader.domain.id)
    session = _member(app, every_feed_reader.alice, path)
    anonymous = _client(app).get(path)
    assert (session.status_code, _titles(session)) == (anonymous.status_code, _titles(anonymous)), path
    assert 'HIDDENPOST' not in _titles(session), path


@pytest.mark.parametrize('path', TOKEN_VIEWS)
def test_every_rss_view_reads_a_token_as_its_user(app, every_feed_reader, path):
    listed, left_out = TOKEN_VIEWS[path]
    path = path.format(domain=every_feed_reader.domain.id)
    response = _client(app).get(path, query_string={'token': 'alice-rss-token'})
    assert response.status_code == 200, path
    assert listed <= _titles(response) and not left_out & _titles(response), (path, _titles(response))
    assert _client(app).get('/f/privfeed.rss').status_code == 404


@pytest.mark.parametrize('path', ['/index/feed/local', '/index/feed/popular', '/index/feed/all',
                                  '/index/feed/subscribed', '/f/lofeed.rss'])
def test_a_members_token_lists_no_private_community_post(app, every_feed_reader, path):
    """A token is a bearer secret, pasted into third-party readers: no RSS feed lists a private community, whoever's
    token it carries. alice is a member of `privy`, which every one of these feeds would otherwise reach."""
    privy = Community.query.filter_by(name='privy').one()
    privy.show_popular = privy.show_all = True
    privy.instance_id = every_feed_reader.world.clearnet.instance_id
    make_feed_item(Feed.query.filter_by(machine_name='lofeed').one(), privy)
    db.session.commit()
    response = _client(app).get(path, query_string={'token': 'alice-rss-token'})
    assert response.status_code == 200, path
    assert 'PUBLICPOST' in _titles(response) and 'PRIVATEPOST' not in _titles(response), path


@pytest.fixture
def follow_sources(app, scene):
    """alice follows a remote author and a remote booster and has joined the remote server's microblogs view. Each
    source carries a public, a followers-only and an unlisted post, in communities alice is not a member of."""
    world = scene.world
    remote = make_instance('remote.example')
    author, booster, stranger = (make_user(remote, name) for name in ('authorx', 'boosterx', 'strangerx'))
    elsewhere = make_community('elsewhere', host=app.config['SERVER_NAME'])
    microblogs = make_community('microblogs', host=app.config['SERVER_NAME'], kind=COMMUNITY_KIND_MICROBLOGS)
    for followed in (author, booster):
        db.session.add(UserFollower(local_user_id=world.alice.id, remote_user_id=followed.id, is_inward=False,
                                    is_accepted=True))
    world.alice.num_following = 2
    db.session.add(ServerViewMember(user_id=world.alice.id, instance_id=remote.id))
    for source, community, writer in (('AUTHOR', elsewhere, author), ('BOOST', elsewhere, stranger),
                                      ('SERVER', microblogs, stranger)):
        for visibility in ('public', 'followers', 'unlisted'):
            post = _post(app, community, writer)
            _content(post, f'{source}{visibility.upper()}POST')
            post.visibility = visibility
            post.instance_id = remote.id
            if source == 'BOOST':
                db.session.add(PostBoost(user_id=booster.id, post_id=post.id))
    db.session.commit()
    return scene


FOLLOWED_PUBLIC = {'AUTHORPUBLICPOST', 'BOOSTPUBLICPOST', 'SERVERPUBLICPOST'}
FOLLOWED_RESTRICTED = {f'{source}{visibility}POST' for source in ('AUTHOR', 'BOOST', 'SERVER')
                       for visibility in ('FOLLOWERS', 'UNLISTED')}


def test_a_subscribed_feed_by_token_lists_only_public_posts_from_follows_and_joined_servers(app, follow_sources):
    """RSS lists only publicly listable content: a token is a bearer secret, and a followers-only or unlisted post
    reaching it would reach whatever reader it was pasted into."""
    titles = _titles(_client(app).get('/index/feed/subscribed', query_string={'token': 'alice-rss-token'}))
    assert FOLLOWED_PUBLIC <= titles
    assert not titles & FOLLOWED_RESTRICTED, titles & FOLLOWED_RESTRICTED


def test_the_logged_in_home_feed_still_shows_a_follow_its_followers_only_and_unlisted_posts(app, follow_sources):
    """The HTML path is unchanged: there the follow sources admit what the viewer may see (visible_to_sql)."""
    with app.test_request_context('/'):
        g._login_user = follow_sources.alice
        post_ids = get_deduped_post_ids('', [follow_sources.world.clearnet.id], 'new', include_following=True)
        forget_login()
    titles = {post.title for post in Post.query.filter(Post.id.in_(post_ids))}
    assert FOLLOWED_PUBLIC | {'AUTHORFOLLOWERSPOST', 'AUTHORUNLISTEDPOST', 'BOOSTUNLISTEDPOST'} <= titles
    # a boosted followers-only post is for its own author's followers; a joined server gives only public posts
    assert not titles & {'BOOSTFOLLOWERSPOST', 'SERVERFOLLOWERSPOST', 'SERVERUNLISTEDPOST'}


def test_as_rss_reader_puts_the_session_user_back_afterwards(app, scene):
    seen = []
    view = as_rss_reader(lambda: seen.append((current_user.is_authenticated, current_user.get_id())))
    with app.test_request_context('/?token=alice-rss-token'):
        g._login_user = scene.world.bob
        view()
        assert g._login_user is scene.world.bob
        g.pop('_login_user')
        view()
        assert '_login_user' not in g   # never loaded: it is looked up from the session when asked for
    with app.test_request_context('/'):
        view()
    forget_login()
    assert seen == [(True, scene.alice.id), (True, scene.alice.id), (False, None)]


@pytest.mark.parametrize('path', list(TOKEN_VIEWS) + ['/community/clearnet/feed', '/u/alice/feed',
                                                     '/topic/things.rss'])
def test_an_rss_request_looks_its_token_up_once(app, every_feed_reader, path):
    """refuse_if_private_instance, as_rss_reader and local_only_visible_rss each ask who the token names; the
    answer is kept for the request, so the account is queried once."""
    path = path.format(domain=every_feed_reader.domain.id)
    lookups = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if '"user".rss_token = ' in statement:
            lookups.append(statement)
    event.listen(db.engine, 'before_cursor_execute', count)
    try:
        assert _client(app).get(path, query_string={'token': 'alice-rss-token'}).status_code == 200, path
    finally:
        event.remove(db.engine, 'before_cursor_execute', count)
    assert len(lookups) == 1, path


def test_a_kept_token_answer_is_not_carried_into_the_next_request(app, scene):
    """g outlives a request where an app context is kept open (as in these tests): the answer belongs to one
    request object."""
    with app.test_request_context('/?token=alice-rss-token'):
        assert rss_token_user() is scene.alice
    with app.test_request_context('/'):
        assert rss_token_user() is None


def _refuse():
    abort(404)


def _fail():
    raise RuntimeError('the view failed')


@pytest.mark.parametrize('body, raised', [(_refuse, NotFound), (_fail, RuntimeError)])
def test_as_rss_reader_puts_the_session_user_back_when_the_view_raises(app, scene, body, raised):
    """An abort or an error reaches Flask's handlers after the decorator: the error page is the session user's."""
    seen = []
    view = as_rss_reader(lambda: (seen.append(current_user.get_id()), body()))
    with app.test_request_context('/?token=alice-rss-token'):
        g._login_user = scene.world.bob
        with pytest.raises(raised):
            view()
        assert g._login_user is scene.world.bob
    forget_login()
    assert seen == [scene.alice.id]


def test_the_ical_feed_omits_a_local_only_event(app, scene):
    for post in (scene.public, scene.hidden):
        post.type = POST_TYPE_EVENT
        db.session.add(Event(post_id=post.id, start=post.posted_at, end=post.posted_at))
    db.session.commit()
    assert 'HIDDENPOST' not in _text(_anon(app, '/community/clearnet/ical'))
    assert 'HIDDENPOST' in _text(_member(app, scene.alice, '/community/clearnet/ical'))
    assert _anon(app, f'/post/{scene.hidden.id}/ical').status_code == 404


def test_an_ical_feed_a_logged_in_viewer_reads_is_not_for_shared_caches(app, scene):
    """What a logged-in viewer is given can hold local-only events, which a shared cache would hand on to the next
    reader of the URL. Anonymous readers all get the same calendar, which any cache may keep."""
    for post in (scene.public, scene.hidden):
        post.type = POST_TYPE_EVENT
        db.session.add(Event(post_id=post.id, start=post.posted_at, end=post.posted_at))
    db.session.commit()
    for path in ('/community/clearnet/ical', f'/post/{scene.public.id}/ical'):
        assert _anon(app, path).headers['Cache-Control'] == 'public, max-age=3600', path
        assert _member(app, scene.alice, path).headers['Cache-Control'] == 'private, max-age=3600', path
        # Vary: Cookie comes with every request that carries a session cookie (Flask's session interface adds it);
        # StripCookieVaryForAnonymous takes it off a cookie-less request's response, by design, so a CDN may keep it
        assert 'Cookie' in _member(app, scene.alice, path).headers.get('Vary', ''), path
        logged_out = _client(app)
        logged_out.set_cookie('session', 'not-a-session', domain=app.config['SERVER_NAME'])
        response = logged_out.get(path, headers=HTML)
        assert response.headers['Cache-Control'] == 'public, max-age=3600', path
        assert 'Cookie' in response.headers.get('Vary', ''), path
        assert 'Cookie' not in _anon(app, path).headers.get('Vary', ''), path
    assert _member(app, scene.alice, f'/post/{scene.hidden.id}/ical').headers['Cache-Control'] == \
        'private, max-age=3600'


def test_the_sitemap_omits_local_only_posts_even_for_a_logged_in_crawler(app, scene):
    for response in (_anon(app, '/sitemap.xml'), _member(app, scene.alice, '/sitemap.xml')):
        assert response.status_code == 200
        assert f'/post/{scene.public.id}' in _text(response)
        assert f'/post/{scene.hidden.id}' not in _text(response)


# The alpha API: anonymous calls never, a token user always

def _api(app, path, user=None, **query):
    headers = {'Authorization': bearer(user)} if user else {}
    return _client(app).get(f'/api/alpha/{path}', query_string=query, headers=headers)


def _post_ids(response):
    return {item['post']['id'] for item in response.json['posts']}


def _comment_ids(response):
    return {item['comment']['id'] for item in response.json['comments']}


@pytest.mark.parametrize('path', ['post/list', 'post/list2'])
def test_an_anonymous_api_post_list_omits_local_only_posts(app, scene, path):
    anonymous = _post_ids(_api(app, path, type_='All', sort='New'))
    assert scene.public.id in anonymous and scene.hidden.id not in anonymous
    assert scene.hidden.id in _post_ids(_api(app, path, scene.alice, type_='All', sort='New'))


def test_an_anonymous_api_person_listing_omits_local_only_content(app, scene):
    response = _api(app, 'user', person_id=scene.alice.id, include_content='true')
    assert response.status_code == 200
    assert {item['post']['id'] for item in response.json['posts']} == {scene.public.id}
    assert {item['comment']['id'] for item in response.json['comments']} == {scene.ordinary.id}


@pytest.mark.parametrize('query', [{'post_id': None}, {'post_id': None, 'depth_first': 'true'}, {}])
def test_an_anonymous_api_comment_list_omits_local_only_comments(app, scene, query):
    query = {key: scene.public.id if value is None else value for key, value in query.items()}
    anonymous = _comment_ids(_api(app, 'comment/list', **query))
    assert scene.ordinary.id in anonymous and scene.hidden_reply.id not in anonymous
    assert scene.hidden_reply.id in _comment_ids(_api(app, 'comment/list', scene.alice, **query))


def test_anonymous_api_post_replies_omit_local_only_comments(app, scene):
    anonymous = _comment_ids(_api(app, 'post/replies', post_id=scene.public.id))
    assert anonymous == {scene.ordinary.id}
    member = _comment_ids(_api(app, 'post/replies', scene.alice, post_id=scene.public.id))
    assert member == {scene.ordinary.id, scene.hidden_reply.id}


def test_an_anonymous_api_get_of_a_local_only_post_or_comment_is_not_found(app, scene):
    response = _api(app, 'post', id=scene.hidden.id)
    assert response.status_code == 400
    assert _api(app, 'post', id=scene.hidden.id + 1000).json == response.json   # as for a missing post
    assert _api(app, 'post', scene.alice, id=scene.hidden.id).status_code == 200
    assert _api(app, 'comment', id=scene.hidden_reply.id).status_code == 400
    assert _api(app, 'comment', scene.alice, id=scene.hidden_reply.id).status_code == 200


def test_an_anonymous_api_search_omits_local_only_content(app, scene):
    posts = _post_ids(_api(app, 'search', q='body', type_='Posts'))
    assert scene.hidden.id not in posts
    comments = _comment_ids(_api(app, 'search', q='body', type_='Comments'))
    assert scene.hidden_reply.id not in comments


def test_resolve_object_finds_local_only_content_for_a_token_user_only(app, scene):
    """A guard, not a change: resolve_object refuses every anonymous call (PERM-1)."""
    for obj in (scene.hidden, scene.hidden_reply):
        query = {'q': obj.ap_id}
        assert _api(app, 'resolve_object', **query).status_code == 400, obj
        assert _api(app, 'resolve_object', scene.alice, **query).status_code == 200, obj


def test_an_api_post_view_names_no_local_only_cross_post_anonymously(app, scene):
    scene.public.cross_posts = [scene.hidden.id]
    db.session.commit()
    anonymous = _api(app, 'post', id=scene.public.id).json
    assert anonymous['post_view']['post']['cross_posts'] == []
    assert anonymous['cross_posts'] == []
    member = _api(app, 'post', scene.alice, id=scene.public.id).json
    assert [item['post_id'] for item in member['post_view']['post']['cross_posts']] == [scene.hidden.id]
    assert [item['post']['id'] for item in member['cross_posts']] == [scene.hidden.id]


# NNTP: GROUP and ARTICLE answer before AUTHINFO, so an unauthenticated reader is anonymous

@pytest.fixture
def nntp_reader():
    """Sets the authenticated account of this thread's NNTP connection, as _authenticate does."""
    def authenticate(user):
        _tl.user_id = user.id
    yield authenticate
    _tl.__dict__.pop('user_id', None)


def test_an_anonymous_nntp_reader_is_not_given_a_local_only_article(app, scene, nntp_reader):
    domain = app.config['SERVER_NAME']
    server = SimpleNamespace(_app=app, _domain=domain)
    articles = IndexArticleDict(None, app, domain)
    hidden_post, hidden_reply = _make_message_id('post', scene.hidden.id, domain), \
        _make_message_id('reply', scene.hidden_reply.id, domain)
    for message_id in (hidden_post, hidden_reply):
        with pytest.raises(NNTPArticleNotFound):
            PieFedNNTPServer._fetch_body_and_headers(server, message_id)
        with pytest.raises(NNTPArticleNotFound):
            articles[message_id]
    index = CommunityArticleIndex(scene.world.clearnet.id, app, domain)
    assert index.count == 4   # a count leaks nothing
    numbers = {index._id_map[('post', scene.hidden.id)], index._id_map[('reply', scene.hidden_reply.id)]}
    nntp_reader(scene.alice)
    assert 'HIDDENPOST body' in PieFedNNTPServer._fetch_body_and_headers(server, hidden_post)[0]
    assert PieFedNNTPServer._fetch_body_and_headers(server, hidden_reply)[0] == 'HIDDENREPLY body'
    assert articles[hidden_post].subject == 'HIDDENPOST'
    assert articles[hidden_reply].subject == 'Re: PUBLICPOST'
    for number in numbers:   # read by the authenticated reader, so cached in the index every reader shares
        assert index.get_info(number)
    _tl.__dict__.pop('user_id')
    for number in numbers:
        with pytest.raises(NNTPArticleNotFound):
            index.get_info(number)
    ordinary = index.get_info(index._id_map[('reply', scene.ordinary.id)])
    assert ordinary.subject == 'Re: PUBLICPOST'


# The helpers

def test_can_view_is_false_for_local_only_content_without_a_viewer(app, scene):
    assert not can_view(scene.hidden, None)
    assert not can_view(scene.hidden_reply, None)
    assert can_view(scene.hidden, scene.world.bob.id)
    assert can_view(scene.public, None)


def test_local_only_visible_and_without_local_only(app, scene):
    with app.test_request_context('/'):
        assert not local_only.local_only_visible()
        assert local_only.without_local_only(Post.query, Post).filter(Post.id == scene.hidden.id).first() is None
        assert local_only.without_local_only(Post.query, Post, visible=True).filter(Post.id == scene.hidden.id).first()
        assert not local_only.local_only_visible_rss()
    with app.test_request_context('/?token=alice-rss-token'):
        assert not local_only.local_only_visible()   # a token is for RSS views only
        assert local_only.without_local_only(PostReply.query, PostReply).filter(
            PostReply.id == scene.hidden_reply.id).first() is None
        assert local_only.local_only_visible_rss()


ARCHIVED_DIR = 'app/static/media/archived'


@pytest.fixture
def archive_dir():
    """The archive files a test writes, removed afterwards."""
    written = set(glob.glob(f'{ARCHIVED_DIR}/*'))
    yield lambda: set(glob.glob(f'{ARCHIVED_DIR}/*')) - written
    for path in set(glob.glob(f'{ARCHIVED_DIR}/*')) - written:
        if os.path.isfile(path):
            os.unlink(path)


def test_a_thread_holding_a_local_only_reply_is_not_archived(app, scene, archive_dir):
    """An archive is a public file (S3_PUBLIC_URL or app/static/media/archived): it would publish the reply."""
    archive_post(scene.public.id, None)
    db.session.expire_all()
    assert db.session.get(Post, scene.public.id).archived is None
    assert archive_dir() == set()
    assert db.session.get(PostReply, scene.hidden_reply.id).body == 'HIDDENREPLY body'
    assert db.session.get(PostReply, scene.ordinary.id).body == 'PUBLICREPLY body'


def test_a_local_only_post_is_not_archived(app, scene, archive_dir):
    scene.hidden.body = 'HIDDENPOST ' * 30   # long enough to be archived
    db.session.commit()
    archive_post(scene.hidden.id, None)
    db.session.expire_all()
    assert db.session.get(Post, scene.hidden.id).archived is None
    assert archive_dir() == set()
    assert db.session.get(Post, scene.hidden.id).body.startswith('HIDDENPOST')


def test_a_thread_with_no_local_only_content_is_still_archived(app, scene, archive_dir):
    db.session.delete(scene.hidden_reply)
    scene.public.reply_count = 1
    db.session.commit()
    archive_post(scene.public.id, None)
    db.session.expire_all()
    assert db.session.get(Post, scene.public.id).archived
    assert archive_dir()
    assert 'PUBLICREPLY' in _text(_anon(app, f'/post/{scene.public.id}'))


def _shown(entries):
    """{reply id: whether it is shown} over a marked tree."""
    found = {}
    for item in entries:
        found[item['comment'].id] = not isinstance(item['comment'], RestrictedReply)
        found.update(_shown(item['replies']))
    return found


def test_an_archive_from_before_local_only_content_works_out_which_replies_are(app, scene):
    """An archive written before 923e66349 has no 'local_only' key. Each reply is worked out as new_reply would,
    and one that cannot be is treated as local-only."""
    def entry(reply_id, author, replies=(), **extra):
        return {'id': reply_id, 'body': f'body {reply_id}', 'author_id': author, 'replies': list(replies), **extra}
    world = scene.world
    archived = [
        entry(901, world.alice.id, [entry(902, world.alice.id)]),           # the primary domain: open
        entry(903, world.onionite.id, [entry(904, world.alice.id)]),        # local-only author; a reply under it
        entry(905, 999_999),                                                 # no such author
        entry(906, None),                                                    # no author at all
        entry(907, world.alice.id, [entry(908, world.alice.id)], visibility='followers'),   # a stub's child
        entry(909, world.onionite.id, local_only=False),                     # the key, when present, is the answer
    ]
    tree = mark_restricted(convert_archived_replies_to_tree(archived, scene.public), None)
    assert _shown(tree) == {901: True, 902: True, 903: False, 904: False, 905: False, 906: False, 907: False,
                           908: False, 909: True}
    with onion_request(app):   # a member sees them on the onion
        member = mark_restricted(convert_archived_replies_to_tree(archived, scene.public), scene.alice.id)
    assert _shown(member)[903] and _shown(member)[904]
    # follow-up F6, N-m3: off the onion an archived local-only reply's ancestry cannot be read from the database, so
    # it is hidden from a member too (fail closed)
    member = mark_restricted(convert_archived_replies_to_tree(archived, scene.public), scene.alice.id)
    assert not _shown(member)[903] and not _shown(member)[904]


def test_one_archived_branch_works_its_root_out_from_its_real_parent(app, scene, monkeypatch):
    """The comment permalink shows one branch of an archived thread. Its root, from an archive with no 'local_only'
    key, is worked out from the parent it really has: under a local-only reply it is local-only, and under a
    followers-only stub it cannot be worked out, so it is too."""
    def entry(reply_id, replies=(), **extra):
        return {'id': reply_id, 'body': f'body {reply_id}', 'author_id': scene.alice.id, 'replies': list(replies),
                **extra}
    archived = [entry(911, [entry(912, [entry(913)])], local_only=True),
                entry(914, [entry(915)], visibility='followers'),
                entry(916, [entry(917)])]
    monkeypatch.setattr(post_util, 'retrieve_archived_post', lambda url: {'replies': archived})
    scene.public.archived = 'archived.json.gz'
    for root, expected in ((912, {912: False, 913: False}), (915, {915: False}), (917, {917: True})):
        assert _shown(post_util.get_comment_branch(scene.public, root, 'top', None)) == expected, root
    with onion_request(app):   # a member sees it on the onion; off it, fail closed (follow-up F6, N-m3)
        assert _shown(post_util.get_comment_branch(scene.public, 912, 'top', scene.alice)) == {912: True, 913: True}
    assert _shown(post_util.get_comment_branch(scene.public, 912, 'top', scene.alice)) == {912: False, 913: False}
    assert post_util.get_comment_branch(scene.public, 999, 'top', None) == []
