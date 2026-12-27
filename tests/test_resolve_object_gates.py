"""Every way `resolve_object` can return a post, reply, community, user or feed applies the viewer gate the matching
page applies, and a thing the caller may not see is answered exactly as one that does not exist. The local branch (our
own URL) and the stored branch (a peer's ap_id) are both driven, and so is an object fetched from a peer.
"""
import ast
import inspect

import pytest
from flask import g

from app import db
import app.api.alpha.utils.misc as misc
from app.api.alpha.utils.misc import get_resolve_object
from app.constants import POST_STATUS_DRAFT, VISIBILITY_FOLLOWERS
from app.models import CommunityMember, Feed, Post, Role, Site, User, UserFollower, role_grant
from app.storefront import domain_for_host
from tests.factories import make_community, make_instance, make_local_feed, make_post, make_post_reply, make_user
from tests.test_local_only_invisible import _post
from tests.two_domains import request_on

pytestmark = pytest.mark.usefixtures('site')

MISSING = 'https://peer.example/post/424242'


@pytest.fixture(autouse=True)
def api_globals(app, db_session):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)


def caller(name='carol'):
    """A verified local member who holds nothing special."""
    user = make_user(None, name, local=True)
    user.verified = True
    db.session.commit()
    return user


def resolve(user, url, recursive=False):
    return get_resolve_object(None, {'q': url}, user_id=user.id, recursive=recursive)


def refused(user, url, recursive=False):
    """The text of the error `url` is refused with."""
    with pytest.raises(Exception) as caught:
        resolve(user, url, recursive)
    return str(caught.value)


def peer_post(world, community=None):
    """A post from another server, stored in one of our communities, as the inbox leaves it."""
    peer = make_instance('peer.example')
    author = make_user(peer, 'pat')
    post = make_post(community or world.clearnet, author, 'https://peer.example/post/1')
    db.session.commit()
    return post


def peer_reply(post):
    reply = make_post_reply(post, post.author)
    reply.ap_id = 'https://peer.example/comment/1'
    db.session.commit()
    return reply


def _followers_only(post, world):
    post.visibility = VISIBILITY_FOLLOWERS


def _draft(post, world):
    post.status = POST_STATUS_DRAFT


def _deleted(post, world):
    post.deleted = True
    post.deleted_by = world.alice.id


def _banned_community(post, world):
    post.community.banned = True


def _private_community(post, world):
    post.community.private = True


HIDDEN = [_followers_only, _draft, _deleted, _banned_community, _private_community]


def test_a_visible_peer_post_resolves_by_its_ap_id(local_only_invisible_world):
    post = peer_post(local_only_invisible_world)
    assert resolve(caller(), post.ap_id)['post']['post']['id'] == post.id


@pytest.mark.parametrize('hide', HIDDEN)
def test_a_peer_post_the_caller_may_not_open_is_not_found(local_only_invisible_world, hide):
    post = peer_post(local_only_invisible_world)
    hide(post, local_only_invisible_world)
    db.session.commit()
    assert refused(caller(), post.ap_id) == 'No object found.'


def test_a_peer_post_in_a_private_community_resolves_for_a_member(local_only_invisible_world):
    post = peer_post(local_only_invisible_world)
    post.community.private = True
    user = caller()
    db.session.add(CommunityMember(user_id=user.id, community_id=post.community_id))
    db.session.commit()
    assert resolve(user, post.ap_id)['post']['post']['id'] == post.id


def _urls(app, post):
    """Both ways to name a stored peer post: by its ap_id and by our own URL for it."""
    return [post.ap_id, f"https://{app.config['SERVER_NAME']}/post/{post.id}"]


def test_a_post_deleted_by_a_moderator_is_gone_on_both_branches_for_a_reader(app, local_only_invisible_world):
    post = peer_post(local_only_invisible_world)
    post.deleted = True
    post.deleted_by = local_only_invisible_world.alice.id
    db.session.commit()
    user = caller()
    assert [refused(user, url) for url in _urls(app, post)] == ['No object found.'] * 2


def test_a_post_deleted_by_a_moderator_is_still_shown_to_a_moderator_on_both_branches(app, local_only_invisible_world):
    post = peer_post(local_only_invisible_world)
    post.deleted = True
    post.deleted_by = local_only_invisible_world.alice.id
    db.session.commit()
    assert [resolve(local_only_invisible_world.alice, url)['post']['post']['id'] for url in _urls(app, post)] == [post.id] * 2


def test_a_post_its_author_deleted_is_shown_on_both_branches_as_the_post_page_shows_it(app, local_only_invisible_world):
    post = peer_post(local_only_invisible_world)
    post.deleted = True
    post.deleted_by = post.user_id
    db.session.commit()
    user = caller()
    assert [resolve(user, url)['post']['post']['id'] for url in _urls(app, post)] == [post.id] * 2


@pytest.mark.parametrize('hide', HIDDEN)
def test_a_recursive_call_is_gated_too(local_only_invisible_world, hide):
    post = peer_post(local_only_invisible_world)
    hide(post, local_only_invisible_world)
    db.session.commit()
    assert refused(caller(), post.ap_id, recursive=True) == 'No object found.'


def test_a_recursive_call_returns_the_object_for_a_visible_post(local_only_invisible_world):
    post = peer_post(local_only_invisible_world)
    assert resolve(caller(), post.ap_id, recursive=True) == post
    assert isinstance(post, Post)


def test_a_recursive_call_for_a_private_community_is_refused_to_a_non_member(local_only_invisible_world):
    local_only_invisible_world.clearnet.private = True
    db.session.commit()
    assert refused(caller(), local_only_invisible_world.clearnet.ap_profile_id, recursive=True) == 'No object found.'


def test_a_visible_peer_reply_resolves(local_only_invisible_world):
    reply = peer_reply(peer_post(local_only_invisible_world))
    assert resolve(caller(), reply.ap_id)['comment']['comment']['id'] == reply.id


@pytest.mark.parametrize('hide', [_draft, _banned_community, _private_community, _deleted])
def test_a_reply_under_a_post_the_caller_may_not_open_is_not_found(app, local_only_invisible_world, hide):
    post = peer_post(local_only_invisible_world)
    reply = peer_reply(post)
    hide(post, local_only_invisible_world)
    db.session.commit()
    user = caller()
    local = f"https://{app.config['SERVER_NAME']}/comment/{reply.id}"
    assert [refused(user, url) for url in (reply.ap_id, local)] == ['No object found.'] * 2


def test_a_deleted_reply_is_not_found_on_both_branches(app, local_only_invisible_world):
    reply = peer_reply(peer_post(local_only_invisible_world))
    reply.deleted = True
    db.session.commit()
    user = caller()
    local = f"https://{app.config['SERVER_NAME']}/comment/{reply.id}"
    assert [refused(user, url) for url in (reply.ap_id, local)] == ['No object found.'] * 2


def test_a_visible_community_resolves_by_every_route(app, local_only_invisible_world):
    user = caller()
    for url in (local_only_invisible_world.clearnet.ap_profile_id, f"!clearnet@{app.config['SERVER_NAME']}"):
        assert resolve(user, url)['community']['community']['id'] == local_only_invisible_world.clearnet.id


def test_a_private_community_resolves_for_a_member(local_only_invisible_world):
    local_only_invisible_world.clearnet.private = True
    user = caller()
    db.session.add(CommunityMember(user_id=user.id, community_id=local_only_invisible_world.clearnet.id))
    db.session.commit()
    assert resolve(user, local_only_invisible_world.clearnet.ap_profile_id)['community']['community']['id'] == local_only_invisible_world.clearnet.id


@pytest.mark.parametrize('state', ['banned', 'private'])
def test_a_community_the_page_would_refuse_is_not_found_by_every_route(app, local_only_invisible_world, state):
    setattr(local_only_invisible_world.clearnet, state, True)
    db.session.commit()
    user = caller()
    urls = [local_only_invisible_world.clearnet.ap_profile_id, f"!clearnet@{app.config['SERVER_NAME']}",
            f"https://{app.config['SERVER_NAME']}/c/clearnet/"]
    assert [refused(user, url) for url in urls] == ['No object found.'] * 3


def test_a_local_only_community_is_open_to_a_logged_in_reader_and_not_to_a_logged_out_one(app, local_only_invisible_world):
    """On the onion; off it, to nobody."""
    with request_on(app, domain_for_host('abc.onion')):
        assert misc._community_open_to(local_only_invisible_world.hidden, 1) and not misc._community_open_to(local_only_invisible_world.hidden, None)
    assert not misc._community_open_to(local_only_invisible_world.hidden, 1)
    assert misc._community_open_to(local_only_invisible_world.clearnet, None)


def test_a_visible_user_resolves_by_every_route(app, local_only_invisible_world):
    user = caller()
    for url in (local_only_invisible_world.bob.ap_profile_id or f"https://{app.config['SERVER_NAME']}/u/bob",
                f"@bob@{app.config['SERVER_NAME']}", f"https://{app.config['SERVER_NAME']}/u/bob"):
        assert resolve(user, url)['person']['person']['id'] == local_only_invisible_world.bob.id


@pytest.mark.parametrize('state', ['banned', 'deleted'])
def test_a_deleted_or_banned_user_is_not_found_by_every_route(app, local_only_invisible_world, state):
    setattr(local_only_invisible_world.bob, state, True)
    db.session.commit()
    user = caller()
    urls = [f"@bob@{app.config['SERVER_NAME']}", f"https://{app.config['SERVER_NAME']}/u/bob"]
    assert [refused(user, url) for url in urls] == ['No object found.'] * 2


def test_a_local_only_account_is_open_to_a_logged_in_reader_and_not_to_a_logged_out_one(app, local_only_invisible_world):
    """On the onion; off it, to nobody."""
    with request_on(app, domain_for_host('abc.onion')):
        assert misc._user_open_to(local_only_invisible_world.onionite, 1) and not misc._user_open_to(local_only_invisible_world.onionite, None)
    assert not misc._user_open_to(local_only_invisible_world.onionite, 1)
    assert misc._user_open_to(local_only_invisible_world.bob, None)


def feed_url(feed):
    return feed.ap_profile_id


def test_a_public_feed_resolves(local_only_invisible_world):
    feed = make_local_feed('open', public=True)
    assert resolve(caller(), feed_url(feed))['feed']['id'] == feed.id


def test_a_private_feed_is_not_found_to_anyone_but_its_owner_and_an_admin(local_only_invisible_world):
    feed = make_local_feed('closed', public=False)
    owner = caller('olive')
    feed.user_id = owner.id
    db.session.commit()
    assert refused(caller(), feed_url(feed)) == 'No object found.'
    assert resolve(owner, feed_url(feed))['feed']['id'] == feed.id
    assert resolve(local_only_invisible_world.alice, feed_url(feed))['feed']['id'] == feed.id


def test_a_banned_feed_is_not_found(local_only_invisible_world):
    feed = make_local_feed('gone', public=True)
    feed.banned = True
    db.session.commit()
    assert refused(caller(), feed_url(feed)) == 'No object found.'


def _get(app, user, url):
    return app.test_client().get('/api/alpha/resolve_object', query_string={'q': url},
                                 headers={'Authorization': f'Bearer {user.encode_jwt_token()}'})


def _onion(post_or_reply):
    post_or_reply.local_only = True


def _refused_cases(app, world):
    """(kind, why) -> the url of a stored object this caller may not open, for every kind of object."""
    onion = domain_for_host('abc.onion')
    peer = make_instance('peer.example')
    pat = make_user(peer, 'pat')

    followers = make_post(world.clearnet, pat, 'https://peer.example/post/1')
    followers.visibility = VISIBILITY_FOLLOWERS
    onion_post = make_post(world.hidden, pat, 'https://peer.example/post/2')
    onion_post.local_only = True
    private_community = make_community('closed', host=app.config['SERVER_NAME'])
    private_community.private = True
    private_post = make_post(private_community, pat, 'https://peer.example/post/3')
    private_reply = make_post_reply(private_post, pat)
    private_reply.ap_id = 'https://peer.example/comment/3'
    onion_reply = make_post_reply(onion_post, pat)
    onion_reply.ap_id = 'https://peer.example/comment/4'
    onion_reply.local_only = True
    banned = make_user(None, 'banned', local=True)
    banned.banned = True
    banned.ap_profile_id = f"{app.config['SERVER_URL']}/u/banned"
    closed_feed = make_local_feed('closed', public=False)
    onion_feed = make_local_feed('onionfeed', public=True, domain=onion, user=world.onionite)
    db.session.commit()
    return {
        ('post', 'followers-only'): followers.ap_id, ('post', 'onion'): onion_post.ap_id,
        ('reply', 'private'): private_reply.ap_id, ('reply', 'onion'): onion_reply.ap_id,
        ('user', 'banned'): banned.ap_profile_id, ('user', 'onion'): world.onionite.ap_profile_id,
        ('community', 'private'): private_community.ap_profile_id,
        ('community', 'onion'): world.hidden.ap_profile_id,
        ('feed', 'private'): closed_feed.ap_profile_id, ('feed', 'onion'): onion_feed.ap_profile_id,
    }


MISSING_BY_KIND = {'post': '/post/424242', 'reply': '/comment/424242', 'user': '/u/ghost',
                   'community': '/c/ghost', 'feed': '/f/ghost'}


def _answer(response):
    """Everything the caller can read of an answer but the clock."""
    return response.status_code, response.get_data(), {k: v for k, v in response.headers.items() if k != 'Date'}


@pytest.mark.parametrize('kind,why', [('post', 'followers-only'), ('post', 'onion'), ('reply', 'private'),
                                      ('reply', 'onion'), ('user', 'banned'), ('user', 'onion'),
                                      ('community', 'private'), ('community', 'onion'),
                                      ('feed', 'private'), ('feed', 'onion')])
def test_a_refused_object_is_answered_byte_for_byte_as_a_missing_one(app, local_only_invisible_world, monkeypatch, kind, why):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    url = _refused_cases(app, local_only_invisible_world)[(kind, why)]
    user = caller()
    hidden = _get(app, user, url)
    missing = _get(app, user, f"{app.config['SERVER_URL']}{MISSING_BY_KIND[kind]}")
    assert _answer(hidden)[0] == 400 and b'No object found.' in hidden.get_data()
    assert _answer(hidden) == _answer(missing)


@pytest.mark.parametrize('hide', HIDDEN)
def test_a_hidden_post_is_answered_byte_for_byte_as_a_missing_one(app, local_only_invisible_world, monkeypatch, hide):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    post = peer_post(local_only_invisible_world)
    hide(post, local_only_invisible_world)
    db.session.commit()
    user = caller()
    assert _answer(_get(app, user, post.ap_id)) == _answer(_get(app, user, f"{app.config['SERVER_URL']}/post/424242"))


@pytest.mark.parametrize('hide', HIDDEN)
def test_the_protocol_handler_does_not_open_a_peer_post_the_viewer_may_not_open(app, local_only_invisible_world, hide):
    from tests.test_hosted_post_resolve import handler
    post = peer_post(local_only_invisible_world)
    hide(post, local_only_invisible_world)
    db.session.commit()
    response = handler(app, caller(), post.ap_id.replace('https://', 'web+ap://'))
    assert response.status_code == 302 and not response.headers['Location'].endswith(f'/post/{post.id}')


def test_the_protocol_handler_opens_a_visible_peer_post(app, local_only_invisible_world):
    from tests.test_hosted_post_resolve import handler
    post = peer_post(local_only_invisible_world)
    response = handler(app, caller(), post.ap_id.replace('https://', 'web+ap://'))
    assert response.status_code == 302 and response.headers['Location'].endswith(f'/post/{post.id}')


@pytest.fixture
def no_fetch(monkeypatch):
    """Resolving a stored object asks no peer for anything."""
    def refuse(*args, **kwargs):
        raise AssertionError('an outbound fetch')
    monkeypatch.setattr(misc, 'remote_object_to_json', refuse)
    monkeypatch.setattr(misc, 'find_actor_or_create', refuse)


def test_a_reply_under_a_followers_only_post_still_resolves_and_its_post_is_a_stub(app, local_only_invisible_world, no_fetch):
    post = peer_post(local_only_invisible_world)
    reply = peer_reply(post)
    post.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    answer = resolve(caller(), reply.ap_id)
    assert answer['comment']['comment']['id'] == reply.id
    assert answer['comment']['post']['title'] == '' and post.title != ''


def test_a_follower_of_the_author_resolves_the_reply_and_sees_its_followers_only_post(app, local_only_invisible_world, no_fetch):
    post = peer_post(local_only_invisible_world)
    reply = peer_reply(post)
    post.visibility = VISIBILITY_FOLLOWERS
    follower = caller()
    db.session.add(UserFollower(local_user_id=follower.id, remote_user_id=post.user_id, is_accepted=True,
                               is_inward=False))
    db.session.commit()
    answer = resolve(follower, reply.ap_id)
    assert answer['comment']['comment']['id'] == reply.id
    assert answer['comment']['post']['title'] == post.title
    assert resolve(follower, post.ap_id)['post']['post']['id'] == post.id


PARENT = 'https://peer.example/post/9'
CHILD = 'https://peer.example/comment/9'
MENTIONED = 'https://peer.example/u/mia'
MENTIONED2 = 'https://peer.example/u/nobody'


class FakePeer:
    """The peer's documents, and the stored rows its fetches leave. `community_known` is whether `find_community`
    names the child's community without the parent."""

    def __init__(self, world, hide, community_known):
        self.world, self.hide, self.community_known = world, hide, community_known
        self.fetched = []
        self.instance = make_instance('peer.example')
        db.session.commit()

    def remote_object_to_json(self, url, **kwargs):
        self.fetched.append(url)
        return {'id': url, 'type': 'Page' if url == PARENT else 'Note',
                **({'inReplyTo': PARENT, 'cc': [MENTIONED2, MENTIONED]} if url == CHILD else {})}

    def find_actor_or_create(self, url, **kwargs):
        self.fetched.append(url)
        return None

    def find_community(self, ap_json, **kwargs):
        return self.world.clearnet if ap_json['id'] == PARENT or self.community_known else None

    def create_resolved_object(self, query, ap_json, server, community, announce_id, store_ap_json):
        if query == PARENT:
            post = make_post(self.world.clearnet, make_user(self.instance, 'pat'), PARENT)
            self.hide(post, self.world)
            db.session.commit()
            return post
        parent = Post.get_by_ap_id(PARENT)
        if parent is None:
            return None
        reply = make_post_reply(parent, parent.author)
        reply.ap_id = CHILD
        db.session.commit()
        return reply


@pytest.fixture
def peer(local_only_invisible_world, monkeypatch):
    """Installs a FakePeer over misc's fetching functions: `hide` marks the parent as it is stored."""
    def install(hide=_followers_only, community_known=False):
        fake = FakePeer(local_only_invisible_world, hide, community_known)
        for name in ('remote_object_to_json', 'find_actor_or_create', 'find_community', 'create_resolved_object'):
            monkeypatch.setattr(misc, name, getattr(fake, name))
        return fake
    return install


@pytest.mark.parametrize('community_known', [False, True])
def test_a_reply_resolves_when_its_fetched_parent_is_followers_only(peer, community_known):
    fake = peer(_followers_only, community_known)
    answer = resolve(caller(), CHILD)
    assert answer['comment']['comment']['id'] == Post.get_by_ap_id(PARENT).replies[0].id
    assert PARENT in fake.fetched


@pytest.mark.parametrize('community_known', [False, True])
@pytest.mark.parametrize('hide', [_draft, _banned_community, _private_community, _deleted])
def test_a_reply_whose_fetched_parent_the_caller_may_not_open_is_not_found(peer, hide, community_known):
    peer(hide, community_known)
    assert refused(caller(), CHILD) == 'No object found.'


def test_a_banned_account_the_reply_mentions_does_not_stop_it_resolving(local_only_invisible_world, peer):
    fake = peer(_followers_only, community_known=False)
    mia = make_user(fake.instance, 'mia')
    mia.ap_profile_id = MENTIONED
    mia.banned = True
    db.session.commit()
    assert resolve(caller(), CHILD)['comment']['comment']['id']


def test_the_not_found_text_is_one_shared_value():
    literals = [node for node in ast.walk(ast.parse(inspect.getsource(misc)))
                if isinstance(node, ast.Constant) and node.value == 'No object found.']
    assert len(literals) == 1 and misc.NOT_FOUND == 'No object found.'


@pytest.mark.parametrize('hide', HIDDEN)
def test_a_post_fetched_from_a_peer_is_gated_before_it_is_returned(peer, hide):
    fake = peer(hide)
    assert refused(caller(), PARENT) == 'No object found.'
    assert PARENT in fake.fetched and Post.get_by_ap_id(PARENT) is not None   # it was fetched, and then refused


def test_a_post_fetched_from_a_peer_resolves_when_the_caller_may_open_it(peer):
    peer(lambda post, world: None)
    assert resolve(caller(), PARENT)['post']['post']['id'] == Post.get_by_ap_id(PARENT).id


@pytest.mark.parametrize('hide', [_draft, _banned_community, _private_community, _deleted])
def test_a_reply_fetched_from_a_peer_is_gated_by_its_post(peer, hide):
    fake = peer(hide, community_known=True)
    fake.create_resolved_object(PARENT, {}, 'peer.example', None, '', False)   # the parent is already stored
    assert refused(caller(), CHILD) == 'No object found.'
    assert CHILD in fake.fetched


def test_a_reply_fetched_from_a_peer_resolves_when_the_caller_may_open_it(peer):
    fake = peer(lambda post, world: None, community_known=True)
    fake.create_resolved_object(PARENT, {}, 'peer.example', None, '', False)
    assert resolve(caller(), CHILD)['comment']['comment']['id'] == Post.get_by_ap_id(PARENT).replies[0].id


def _banned_user(world):
    world.bob.banned = True
    return world.bob


def _deleted_user(world):
    world.bob.deleted = True
    return world.bob


def _onion_user(world):
    return world.onionite


@pytest.mark.parametrize('pick', [_banned_user, _deleted_user, _onion_user])
def test_a_recursive_call_is_gated_for_a_user(app, local_only_invisible_world, pick):
    user = pick(local_only_invisible_world)
    user.ap_profile_id = user.ap_profile_id or f"{app.config['SERVER_URL']}/u/{user.user_name}"
    db.session.commit()
    assert refused(caller(), user.ap_profile_id, recursive=True) == 'No object found.'


def test_a_recursive_call_returns_the_user_object_for_a_visible_one(app, local_only_invisible_world):
    local_only_invisible_world.bob.ap_profile_id = f"{app.config['SERVER_URL']}/u/bob"
    db.session.commit()
    assert resolve(caller(), local_only_invisible_world.bob.ap_profile_id, recursive=True) == local_only_invisible_world.bob


def _banned_feed(feed, owner):
    feed.banned = True


def _private_feed(feed, owner):
    feed.public = False


def _onion_feed(feed, owner):
    feed.site_domain_id = domain_for_host('abc.onion').id


@pytest.mark.parametrize('hide', [_banned_feed, _private_feed, _onion_feed])
def test_a_recursive_call_is_gated_for_a_feed(local_only_invisible_world, hide):
    feed = make_local_feed('inner', public=True, user=local_only_invisible_world.bob)
    hide(feed, local_only_invisible_world.bob)
    db.session.commit()
    assert refused(caller(), feed.ap_profile_id, recursive=True) == 'No object found.'


def test_a_recursive_call_returns_the_feed_object_for_a_visible_one(local_only_invisible_world):
    feed = make_local_feed('inner', public=True, user=local_only_invisible_world.bob)
    assert resolve(caller(), feed.ap_profile_id, recursive=True) == feed
    assert isinstance(feed, Feed)


def moderator_of(community):
    user = caller('mona')
    db.session.add(CommunityMember(user_id=user.id, community_id=community.id, is_moderator=True))
    db.session.commit()
    return user


def an_admin():
    user = caller('adam')
    role = Role.admin() or Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    assert user.id != 1 and db.session.get(User, user.id).is_admin()
    return user


def test_a_moderator_resolves_what_a_private_community_keeps_from_others(local_only_invisible_world):
    post = peer_post(local_only_invisible_world)
    post.community.private = True
    mona = moderator_of(post.community)
    db.session.commit()
    assert resolve(mona, post.ap_id)['post']['post']['id'] == post.id
    assert resolve(mona, local_only_invisible_world.clearnet.ap_profile_id)['community']['community']['id'] == local_only_invisible_world.clearnet.id
    assert refused(caller(), post.ap_id) == refused(caller('nobody'), local_only_invisible_world.clearnet.ap_profile_id) == 'No object found.'


def test_a_moderator_resolves_a_post_a_moderator_removed_and_a_reader_does_not(app, local_only_invisible_world):
    post = peer_post(local_only_invisible_world)
    post.deleted = True
    post.deleted_by = local_only_invisible_world.alice.id
    mona = moderator_of(post.community)
    assert [resolve(mona, url)['post']['post']['id'] for url in _urls(app, post)] == [post.id] * 2
    assert [refused(caller(), url) for url in _urls(app, post)] == ['No object found.'] * 2


def test_an_admin_resolves_a_removed_post_and_a_private_feed_and_a_reader_does_not(app, local_only_invisible_world):
    post = peer_post(local_only_invisible_world)
    post.deleted = True
    post.deleted_by = local_only_invisible_world.alice.id
    feed = make_local_feed('closed', public=False, user=local_only_invisible_world.bob)
    db.session.commit()
    admin = an_admin()
    assert [resolve(admin, url)['post']['post']['id'] for url in _urls(app, post)] == [post.id] * 2
    assert resolve(admin, feed.ap_profile_id)['feed']['id'] == feed.id
    assert [refused(caller(), url) for url in (*_urls(app, post), feed.ap_profile_id)] == ['No object found.'] * 3


@pytest.mark.parametrize('state', ['private', 'banned'])
def test_an_admin_is_refused_a_community_the_page_refuses_to_an_admin(local_only_invisible_world, state):
    setattr(local_only_invisible_world.clearnet, state, True)
    db.session.commit()
    assert refused(an_admin(), local_only_invisible_world.clearnet.ap_profile_id) == 'No object found.'


def test_a_failure_other_than_not_found_on_the_way_is_not_swallowed(peer, monkeypatch):
    fake = peer(_followers_only, community_known=False)

    def broken(url, **kwargs):
        if url == PARENT:
            raise Exception('peer down')
        return FakePeer.remote_object_to_json(fake, url)
    monkeypatch.setattr(misc, 'remote_object_to_json', broken)
    assert refused(caller(), CHILD) == 'peer down'


def test_a_caller_with_no_id_is_not_found_for_what_is_not_stored_here():
    with pytest.raises(Exception) as caught:
        get_resolve_object(None, {'q': 'https://peer.example/post/5'}, user_id=0)
    assert str(caught.value) == 'No object found.'


def _targets(app, world):
    """What an inReplyTo can name instead of a post: nothing stored, or an account, community or feed, hidden or not."""
    base = app.config['SERVER_URL']
    onion = domain_for_host('abc.onion')
    banned = make_user(None, 'banned', local=True)
    banned.banned = True
    banned.ap_profile_id = f'{base}/u/banned'
    closed = make_community('closed', host=app.config['SERVER_NAME'])
    closed.private = True
    private_feed = make_local_feed('closed', public=False)
    onion_feed = make_local_feed('onionfeed', public=True, domain=onion, user=world.onionite)
    world.bob.ap_profile_id = f'{base}/u/bob'
    db.session.commit()
    return {'missing': 'https://peer.example/post/424242', 'onion user': world.onionite.ap_profile_id,
            'banned user': banned.ap_profile_id, 'private community': closed.ap_profile_id,
            'private feed': private_feed.ap_profile_id, 'onion feed': onion_feed.ap_profile_id,
            'visible user': world.bob.ap_profile_id, 'visible community': world.clearnet.ap_profile_id}


@pytest.mark.parametrize('name', ['onion user', 'banned user', 'private community', 'private feed', 'onion feed',
                                  'visible user', 'visible community'])
def test_a_reply_to_an_account_community_or_feed_is_answered_as_a_reply_to_nothing(app, local_only_invisible_world, monkeypatch, name):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    targets = _targets(app, local_only_invisible_world)
    in_reply_to = {}

    def document(url, **kwargs):
        return {'id': url, 'type': 'Note', 'inReplyTo': in_reply_to['to']} if url == CHILD else None
    monkeypatch.setattr(misc, 'remote_object_to_json', document)
    monkeypatch.setattr(misc, 'find_actor_or_create', lambda *a, **k: None)
    monkeypatch.setattr(misc, 'find_community', lambda *a, **k: None)
    monkeypatch.setattr(misc, 'create_resolved_object', lambda *a, **k: None)
    user = caller()
    answers = {}
    for key in ('missing', name):
        in_reply_to['to'] = targets[key]
        answers[key] = _answer(_get(app, user, CHILD))
    assert answers['missing'][0] == 400 and b'No object found.' in answers['missing'][1]
    assert answers[name] == answers['missing']


def test_a_followers_only_reply_is_refused_to_a_non_follower_as_a_missing_one(app, local_only_invisible_world, no_fetch, monkeypatch):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    post = peer_post(local_only_invisible_world)
    reply = peer_reply(post)
    post.visibility = reply.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    user = caller()
    assert refused(user, reply.ap_id) == 'No object found.'
    assert _answer(_get(app, user, reply.ap_id)) == _answer(_get(app, user, f"{app.config['SERVER_URL']}/comment/424242"))
