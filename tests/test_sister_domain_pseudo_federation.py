"""A reply, vote or post from one domain we host to another is stored directly, and remote followers get it from the
right domain.

The primary domain and shop.example share one database, so nothing is sent to ourselves over the network. A remote
server following the community gets what it would get from two separate servers: the community's Announce, signed with
the community's key, wrapping the shop account's activity.

Actions run through the shared function their route calls, in a request to the actor's domain, with Celery eager.
Outbound requests are recorded at the HTTP layer (respx), and a signature is checked by replaying the request into
production's verifier.
"""
import json
from types import SimpleNamespace

import pytest
from flask import g, request
from flask_login import login_user

import app as app_pkg
from app import cache, db
from app.activitypub.signature import POST_REQUIRED, HttpSignature
from app.activitypub.signature_errors import KeyMismatchError
from app.constants import NOTIF_POST, POST_TYPE_ARTICLE, SRC_API
from app.models import ActivityPubLog, Notification, Post, PostReply, PostVote, Site, SiteDomain
from app.shared.post import make_post as shared_make_post, vote_for_post
from app.shared.reply import make_reply
from app.storefront import clear_domain_cache, domain_for_host, is_hosted_uri
from tests.factories import bearer, make_community_member, make_follow, make_instance, make_notification_subscription, \
    make_user
from tests.test_per_domain_object_ids import _keyed, a_post
from tests.test_per_domain_signing import _key_id
from tests.test_shared_post_edit import _api_input
from tests.two_domains import FIRST, request_on

pytestmark = pytest.mark.usefixtures('site')

SHOP = 'shop.example'
FIRST_BASE, SHOP_BASE = f'https://{FIRST}', f'https://{SHOP}'
PEER_INBOX = 'https://peer.example/inbox'
PIEFED_INBOX = 'https://pf.example/inbox'
MASTO_INBOX = 'https://masto.example/inbox'


def _peer(domain, software):
    instance = make_instance(domain, software=software)
    instance.inbox = f'https://{domain}/inbox'
    db.session.commit()
    return instance


@pytest.fixture
def world(app, two_domains):
    """hal on the primary domain and sam on shop.example, a community on each (pit on the primary domain, wares on
    shop.example), each with its own key, and rem on peer.example (Lemmy) following both. hal has a post in pit and sam
    one in wares, each author subscribed to its replies.
    """
    first = two_domains.domains[0]
    db.session.add(SiteDomain(domain=SHOP, scheme='https', federates=True))
    db.session.commit()
    clear_domain_cache()
    shop = domain_for_host(SHOP)
    hal, sam = two_domains.local_user('hal', first), two_domains.local_user('sam', shop)
    pit, wares = two_domains.local_community('pit', first), two_domains.local_community('wares', shop)
    for row, kind in ((hal, 'u'), (sam, 'u'), (pit, 'c'), (wares, 'c')):
        _keyed(row, kind)
    rem = make_user(_peer('peer.example', 'lemmy'), 'rem')
    for community in (pit, wares):
        make_community_member(rem, community)
    hello, wares_post = a_post(pit, hal, 'hello'), a_post(wares, sam, 'wares news')
    for author, post in ((hal, hello), (sam, wares_post)):
        make_notification_subscription(author, post.id, NOTIF_POST)
    cache.clear()
    yield SimpleNamespace(first=first, shop=shop, hal=hal, sam=sam, pit=pit, wares=wares, rem=rem, hello=hello,
                          wares_post=wares_post)
    clear_domain_cache()


def _act(app, domain, user, action):
    """`action` in a request addressed to `domain` with `user` signed in, as the route calling it runs."""
    with request_on(app, domain):
        g.site = db.session.get(Site, 1)
        login_user(user)
        return action()


def _reply(app, author, domain, post):
    payload = {'body': 'a sister reply', 'notify_author': True, 'language_id': None, 'distinguished': False}
    return _act(app, domain, author, lambda: make_reply(payload, post, None, SRC_API, auth=bearer(author))[1])


def _sent(wire):
    """Each request that left the server: (url, body, keyId, the httpx request)."""
    return [(str(call.request.url), json.loads(call.request.content), _key_id(call.request), call.request)
            for call in wire.calls]


def _nothing_hosted(wire):
    """Assert that no request went to a domain we host. The log is checked too: post_request logs a refused hosted
    delivery, or one to a hosted row's empty inbox, as a failure.
    """
    assert [url for url, *_ in _sent(wire) if is_hosted_uri(url)] == []
    assert [log.result for log in db.session.query(ActivityPubLog).filter_by(direction='out')] == \
        ['success'] * len(wire.calls)


def _verifies_at(monkeypatch, app, sent_request, public_key):
    """Production's verifier, run as the peer the request was addressed to would run it."""
    host = sent_request.url.host
    with monkeypatch.context() as peer:
        peer.setitem(app.config, 'SERVER_NAME', host)
        peer.setitem(app.config, 'SERVER_URL', f'https://{host}')
        with app.test_request_context(sent_request.url.raw_path.decode(), method=sent_request.method,
                                      headers=dict(sent_request.headers), data=sent_request.content):
            return HttpSignature.verify_request(request, public_key, POST_REQUIRED, enforce=True)


def _the_announce(wire, inbox, community):
    """The one delivery, to `inbox`: an Announce by `community`, on its domain, under its key."""
    sent = _sent(wire)
    assert [url for url, *_ in sent] == [inbox]
    _, body, key_id, sent_request = sent[0]
    base = community.public_url().split('/c/')[0]
    assert body['type'] == 'Announce'
    assert body['actor'] == community.public_url()
    assert body['id'].startswith(f'{base}/')
    assert key_id == f'{community.public_url()}#main-key'
    return body, sent_request


def test_a_shop_users_reply_on_a_first_post_is_stored_and_announced_by_default_domains_community(app, world, no_http_to_hosted_wire,
                                                                                    monkeypatch):
    """sam has a remote follower here, whose inbox must get nothing: a public comment goes to the community, not to its
    author's followers.
    """
    make_follow(world.sam, make_user(_peer('masto.example', 'mastodon'), 'max'), is_inward=True)

    reply = _reply(app, world.sam, world.shop, world.hello)

    assert MASTO_INBOX not in [url for url, *_ in _sent(no_http_to_hosted_wire)]
    stored = db.session.get(PostReply, reply.id)
    assert stored is not None and stored.post_id == world.hello.id and stored.user_id == world.sam.id
    assert stored.ap_id.startswith(f'{SHOP_BASE}/')
    _nothing_hosted(no_http_to_hosted_wire)

    announce, sent_request = _the_announce(no_http_to_hosted_wire, PEER_INBOX, world.pit)
    assert _verifies_at(monkeypatch, app, sent_request, world.pit.public_key) is True
    create = announce['object']
    assert create['type'] == 'Create'
    assert create['actor'] == f'{SHOP_BASE}/u/sam'
    assert create['id'].startswith(f'{SHOP_BASE}/')
    assert create['object']['id'] == stored.ap_id
    assert create['object']['inReplyTo'] == world.hello.public_url()
    assert create['audience'] == world.pit.public_url()

    notification = db.session.query(Notification).filter_by(user_id=world.hal.id).one()
    assert notification.author_id == world.sam.id
    assert notification.targets['comment_id'] == reply.id


def test_a_first_users_reply_in_a_shop_community_is_announced_by_the_shops_community(app, world, no_http_to_hosted_wire,
                                                                                   monkeypatch):
    """The mirror: the community, not the replier, decides which domain Announces."""
    reply = _reply(app, world.hal, world.first, world.wares_post)

    stored = db.session.get(PostReply, reply.id)
    assert stored.ap_id.startswith(f'{FIRST_BASE}/')
    _nothing_hosted(no_http_to_hosted_wire)

    announce, sent_request = _the_announce(no_http_to_hosted_wire, PEER_INBOX, world.wares)
    assert announce['actor'] == f'{SHOP_BASE}/c/wares'
    assert _verifies_at(monkeypatch, app, sent_request, world.wares.public_key) is True
    create = announce['object']
    assert create['type'] == 'Create'
    assert create['actor'] == f'{FIRST_BASE}/u/hal'
    assert create['id'].startswith(f'{FIRST_BASE}/')
    assert create['object']['id'] == stored.ap_id

    notification = db.session.query(Notification).filter_by(user_id=world.sam.id).one()
    assert notification.author_id == world.hal.id


def test_the_announce_does_not_verify_under_the_repliers_key(app, world, no_http_to_hosted_wire, monkeypatch):
    """Shows that `_verifies_at` can refuse."""
    _reply(app, world.sam, world.shop, world.hello)
    _, sent_request = _the_announce(no_http_to_hosted_wire, PEER_INBOX, world.pit)
    with pytest.raises(KeyMismatchError, match='Signature mismatch'):
        _verifies_at(monkeypatch, app, sent_request, world.sam.public_key)


def test_a_shop_users_vote_on_a_first_post_is_stored_and_announced_by_default_domains_community(app, world, no_http_to_hosted_wire,
                                                                                   monkeypatch):
    before = db.session.get(Post, world.hello.id).up_votes or 0
    _act(app, world.shop, world.sam,
         lambda: vote_for_post(world.hello.id, 'upvote', True, None, SRC_API, auth=bearer(world.sam)))

    db.session.expire_all()
    assert db.session.query(PostVote).filter_by(user_id=world.sam.id, post_id=world.hello.id).one().effect > 0
    assert db.session.get(Post, world.hello.id).up_votes == before + 1
    _nothing_hosted(no_http_to_hosted_wire)

    announce, sent_request = _the_announce(no_http_to_hosted_wire, PEER_INBOX, world.pit)
    assert _verifies_at(monkeypatch, app, sent_request, world.pit.public_key) is True
    like = announce['object']
    assert like['type'] == 'Like'
    assert like['actor'] == f'{SHOP_BASE}/u/sam'
    assert like['id'].startswith(f'{SHOP_BASE}/')
    assert like['object'] == world.hello.public_url()


@pytest.fixture
def notifs(app, monkeypatch):
    """The piefed_notifs channel switched on: what `redis_client.publish` was handed, as (channel, decoded payload)."""
    published = []
    monkeypatch.setitem(app.config, 'NOTIF_SERVER', 'https://notifs.example')
    monkeypatch.setattr(app_pkg.redis_client, 'publish',
                        lambda channel, payload: published.append((channel, json.loads(payload))))
    return published


def test_with_the_notifs_channel_a_shop_users_vote_is_published_for_the_peer_and_never_for_a_hosted_inbox(
        app, world, no_http_to_hosted_wire, notifs, monkeypatch):
    """With NOTIF_SERVER set, votes leave through piefed_notifs and not over HTTP. A stale peer row whose inbox names
    shop.example follows pit too, which is the one way a hosted inbox can reach the fan-out.
    """
    stale = make_instance('mirror.example', software='lemmy')
    stale.inbox = 'https://Shop.Example/inbox'
    make_community_member(make_user(stale, 'mira'), world.pit)

    _act(app, world.shop, world.sam,
         lambda: vote_for_post(world.hello.id, 'upvote', True, None, SRC_API, auth=bearer(world.sam)))

    assert no_http_to_hosted_wire.calls.call_count == 0
    urls = [url for _, payload in notifs for url in payload['urls']]
    assert [url for url in urls if is_hosted_uri(url)] == []
    assert urls == [PEER_INBOX]
    (channel, payload), = notifs
    assert channel == 'http_posts:activity'
    announce = json.loads(payload['data'])
    assert announce['type'] == 'Announce' and announce['actor'] == world.pit.public_url()
    assert announce['object']['type'] == 'Like' and announce['object']['actor'] == f'{SHOP_BASE}/u/sam'


def test_with_the_notifs_channel_a_reply_still_goes_over_http_and_never_to_a_hosted_inbox(
        app, world, no_http_to_hosted_wire, notifs, monkeypatch):
    """An outgoing vote uses the channel; a reply does not."""
    _reply(app, world.sam, world.shop, world.hello)

    assert notifs == []
    _nothing_hosted(no_http_to_hosted_wire)
    _, sent_request = _the_announce(no_http_to_hosted_wire, PEER_INBOX, world.pit)
    assert _verifies_at(monkeypatch, app, sent_request, world.pit.public_key) is True


def test_a_shop_users_post_in_a_first_community_reaches_community_and_author_followers(app, world, no_http_to_hosted_wire,
                                                                                     monkeypatch):
    """The community's followers and the author's PieFed and Mbin followers get the community's Announce. Any other
    follower, here Mastodon, gets the author's own Create.
    """
    piefed_fan = make_user(_peer('pf.example', 'piefed'), 'pia')
    masto_fan = make_user(_peer('masto.example', 'mastodon'), 'max')
    for fan in (piefed_fan, masto_fan):
        make_follow(world.sam, fan, is_inward=True)
    world.sam.microblog_feed = 'community'   # his followers are sent his community posts (app.microblog_feed)
    db.session.commit()

    _, post = _act(app, world.shop, world.sam,
                   lambda: shared_make_post(_api_input(title='from the shop'), world.pit, POST_TYPE_ARTICLE, SRC_API,
                                            auth=bearer(world.sam)))

    stored = db.session.get(Post, post.id)
    assert stored.community_id == world.pit.id and stored.ap_id.startswith(f'{SHOP_BASE}/')
    _nothing_hosted(no_http_to_hosted_wire)

    by_inbox = {url: (body, key_id, sent_request) for url, body, key_id, sent_request in _sent(no_http_to_hosted_wire)}
    assert sorted(by_inbox) == sorted([PEER_INBOX, PIEFED_INBOX, MASTO_INBOX])
    assert len(no_http_to_hosted_wire.calls) == 3
    for inbox in (PEER_INBOX, PIEFED_INBOX):
        body, key_id, sent_request = by_inbox[inbox]
        assert body['type'] == 'Announce' and body['actor'] == world.pit.public_url()
        assert body['id'].startswith(f'{FIRST_BASE}/')
        assert key_id == f'{world.pit.public_url()}#main-key'
        assert _verifies_at(monkeypatch, app, sent_request, world.pit.public_key) is True
        assert body['object']['type'] == 'Create'
        assert body['object']['actor'] == f'{SHOP_BASE}/u/sam'
        assert body['object']['id'].startswith(f'{SHOP_BASE}/')
        assert body['object']['object']['id'] == stored.ap_id
    body, key_id, sent_request = by_inbox[MASTO_INBOX]
    assert body['type'] == 'Create' and body['actor'] == f'{SHOP_BASE}/u/sam'
    assert body['id'].startswith(f'{SHOP_BASE}/')
    assert key_id == f'{SHOP_BASE}/u/sam#main-key'
    assert _verifies_at(monkeypatch, app, sent_request, world.sam.public_key) is True
    assert body['object']['id'] == stored.ap_id
