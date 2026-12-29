"""Each ActivityPub document in `SERVED` parses as the type Lemmy reads it into. `NOT_HERE` lists every other
ActivityPub GET route, with why Lemmy never parses it or which test checks it.

The contract is Lemmy 0.19's own serde types (tests/fixtures/ap_contracts/lemmy.json, read from its source by
interop/rust_models.py), applied by tests/ap_peer_contract.py. A refusal is a document Lemmy drops, with every activity
that needed it; a loss is a field it silently drops. Each document is checked signed and unsigned, with secure mode on
and off.
"""
from types import SimpleNamespace

import pytest

from app import db
from app.models import Site
from tests.ap_peer_contract import check, contract
from tests.factories import make_chat_message, make_community, make_community_member, make_instance, make_post, \
    make_post_reply, make_user, signed_get_headers
from tests.test_actor_profiles import seed_actors
from tests.test_ap_content_objects import AP_ACCEPT

SERVER = 'https://test.piefed.local'
UA = 'Lemmy/0.19.22; +https://peer2.example'

# Every other ActivityPub GET route, and why Lemmy 0.19 never parses it as one of its types, or which test
# checks it. A route in neither table fails test_every_activitypub_get_route_is_accounted_for.
NOT_HERE = {
    '/c/<community_name>/p/<int:post_id>/<slug>': 'the same Page as /post/<id>, under its slug',
    '/post/<int:post_id>/': 'the same Page as /post/<id>',
    '/u/<actor>/outbox': 'Lemmy never fetches a person\'s outbox',
    '/u/<actor>/followers': 'Lemmy never fetches a person\'s collections',
    '/u/<actor>/following': 'Lemmy never fetches a person\'s collections',
    '/u/<actor>/featured': 'Lemmy never fetches a person\'s collections',
    '/u/<actor>/featured_tags': 'Lemmy never fetches a person\'s collections',
    '/u/<actor>/endorsements': 'Lemmy never fetches a person\'s collections',
    '/u/<actor>/liked': 'Lemmy never fetches a person\'s collections',
    '/u/<actor>/notifications': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/bookmarks': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/search': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/tag': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/blocked/<any(communities, servers, websites):mutes_list>':
        'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/<any(muted, filters):mutes_list>': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/filters/<int:filter_id>': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/communities': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/communities/all': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/feeds/own': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/feeds/all': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/feeds/<int:feed_id>': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/topics': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/topics/<int:topic_id>': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/communities/<int:community_id>': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/communities/<int:community_id>/reports': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/communities/<int:community_id>/bans': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/review': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/settings': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/emoji': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/communities/form': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/communities/<int:community_id>/settings': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/communities/<int:community_id>/<any(moderators, owners):collection>':
        'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/posts/<int:post_id>/comments': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/timelines/<any(following, local, federated, communities):collection>':
        'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/tube/<any(trending, recent, subscriptions, local):collection>':
        'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/blocked': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/person': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/person/posts': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/person/comments': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/media': 'the owner\'s own C2S upload limits, which Lemmy never fetches',
    '/u/<actor>/media/<int:file_id>': 'the owner\'s own C2S upload, which Lemmy never fetches',
    '/u/<actor>/conversations': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/u/<actor>/conversations/<int:conversation_id>': 'the owner\'s own C2S read, which Lemmy never fetches',
    '/c/<actor>/following': 'Lemmy never fetches it (a Group follows nothing in Lemmy)',
    '/c/<actor>/subscribe': 'a page for people, not ActivityPub',
    '/post/<int:post_id>/<any(likes, dislikes, shares):collection>': 'Lemmy never fetches vote collections',
    '/comment/<int:comment_id>/<any(likes, dislikes):collection>': 'Lemmy never fetches vote collections',
    '/post/<int:post_id>/context': 'Lemmy 0.19 does not fetch conversation contexts',
    '/post/<int:post_id>/replies': 'Lemmy 0.19 does not fetch replies collections',
    '/b/<actor>': 'a blocklist actor, which only PieFed reads',
    '/b/<actor>/followers': 'a blocklist actor, which only PieFed reads',
    '/b/<actor>/following': 'a blocklist actor, which only PieFed reads',
    '/b/<actor>/moderators': 'a blocklist actor, which only PieFed reads',
    '/b/<actor>/outbox': 'a blocklist actor, which only PieFed reads',
    '/f/<actor>': 'a feed: tests/test_ap_contract_lemmy_domains.py',
    '/f/<actor>/<feed_owner>': 'a feed: tests/test_ap_contract_lemmy_domains.py',
    '/f/<actor>/followers': 'a feed\'s collections, which Lemmy never fetches',
    '/f/<actor>/following': 'a feed\'s collections, which Lemmy never fetches',
    '/f/<actor>/moderators': 'a feed\'s collections, which Lemmy never fetches',
    '/f/<actor>/outbox': 'a feed\'s collections, which Lemmy never fetches',
    '/activities/<type>/<id>': 'spec §5: an announced activity Lemmy dereferences, with the activities we send',
    '/.well-known/webfinger': 'WebFinger: tests/test_ap_contract_lemmy_domains.py',
    '/.well-known/nodeinfo': 'NodeInfo: tests/test_ap_contract_lemmy_domains.py',
    '/nodeinfo/2.0': 'NodeInfo: tests/test_ap_contract_lemmy_domains.py', '/nodeinfo/2.0.json': 'NodeInfo: tests/test_ap_contract_lemmy_domains.py',
    '/nodeinfo/2.1': 'NodeInfo: tests/test_ap_contract_lemmy_domains.py', '/nodeinfo/2.1.json': 'NodeInfo: tests/test_ap_contract_lemmy_domains.py',
    '/.well-known/host-meta': 'Lemmy does not read host-meta', '/.well-known/host-meta.json': 'Lemmy does not read it',
}
# Routes in the ActivityPub blueprint that are not ActivityPub documents at all.
NOT_ACTIVITYPUB = ('/api/', '/activitypub/externalInteraction', '/activity_result/', '/quote_boost_auth', '/testredis')
INBOXES = ('/inbox', '/site_inbox')

# Served only to a signed fetch from a party to it: anyone else gets a 404, which Lemmy never parses.
SIGNED_ONLY = {'/private_message/{message}'}
# path template -> the type Lemmy deserializes that document into (its `impl Object`'s Kind, or the collection's)
SERVED = {
    '/u/{user}': 'Person',
    '/c/{community}': 'Group',
    '/actor': 'Instance',
    '/': 'Instance',   # Lemmy fetches a new server's root as its site actor
    '/post/{post}': 'Page',
    '/comment/{reply}': 'Note',
    '/private_message/{message}': 'ChatMessage',
    '/c/{community}/outbox': 'GroupOutbox',
    '/c/{community}/followers': 'GroupFollowers',
    '/c/{community}/moderators': 'GroupModerators',
    '/c/{community}/featured': 'GroupFeatured',
}


# the route rule each SERVED path template is served by
RULE = {'/u/{user}': '/u/<actor>', '/c/{community}': '/c/<actor>', '/actor': '/actor', '/': '/',
        '/post/{post}': '/post/<int:post_id>', '/comment/{reply}': '/comment/<int:comment_id>',
        '/private_message/{message}': '/private_message/<int:message_id>',
        '/c/{community}/outbox': '/c/<actor>/outbox', '/c/{community}/followers': '/c/<actor>/followers',
        '/c/{community}/moderators': '/c/<actor>/moderators', '/c/{community}/featured': '/c/<actor>/featured'}


def test_every_activitypub_get_route_is_accounted_for(app):
    rules = {rule.rule for rule in app.url_map.iter_rules()
             if rule.endpoint.startswith('activitypub.') and 'GET' in rule.methods}
    unaccounted = {rule for rule in rules if rule not in set(RULE.values()) | set(NOT_HERE)
                   and not rule.startswith(NOT_ACTIVITYPUB) and not rule.endswith(INBOXES)}
    assert unaccounted == set(), 'add each to SERVED (checked against Lemmy) or to NOT_HERE, with the reason'
    assert set(RULE) == set(SERVED)
    stale = set(NOT_HERE) - rules
    assert stale == set(), 'routes that no longer exist'


@pytest.fixture
def world(app, db_session):
    """Local content by alice and bob, and `signer`, a Lemmy user to whom the private message is addressed."""
    seed_actors()
    alice = make_user(None, 'alice', local=True, with_keys=True)
    bob = make_user(None, 'bob', local=True, with_keys=True)
    for user in (alice, bob):   # as registration stores them
        user.ap_profile_id = user.ap_public_url = f'{SERVER}/u/{user.user_name}'
    community = make_community(name='books')
    community.public_key, community.private_key = alice.public_key, alice.private_key
    make_community_member(alice, community, is_moderator=True)
    post = make_post(community, alice, None, title='a post')
    post.ap_id = f'{SERVER}/post/{post.id}'
    reply = make_post_reply(post, bob)
    reply.ap_id = f'{SERVER}/comment/{reply.id}'
    peer = make_instance('peer2.example')
    peer.software = 'lemmy'
    signer = make_user(peer, 'carol', with_keys=True)
    message = make_chat_message(alice, signer, None)
    message.body_html = '<p>a message</p>'
    message.ap_id = f'{SERVER}/private_message/{message.id}'
    db.session.commit()
    return SimpleNamespace(names={'user': 'alice', 'community': 'books', 'post': post.id, 'reply': reply.id,
                                  'message': message.id}, signer=signer)


def _get(app, path, signer=None):
    """GET `path` with Lemmy's User-Agent, signed by `signer` when given."""
    headers = signed_get_headers(path, signer) if signer else {'Accept': AP_ACCEPT}
    headers['User-Agent'] = UA
    with app.test_client() as client:
        return client.get(path, headers=headers)


def _secure(on: bool):
    """Turn secure mode (signed fetches only) on or off."""
    db.session.get(Site, 1).require_signed_fetch = on
    db.session.commit()


@pytest.mark.parametrize('form', ['open, unsigned', 'open, signed', 'secure, signed', 'secure, unsigned'])
@pytest.mark.parametrize('template, kind', SERVED.items())
def test_lemmy_reads_what_we_serve(app, world, template, kind, form):
    _secure(form.startswith('secure'))
    path = template.format(**world.names)

    response = _get(app, path, world.signer if form.endswith(', signed') else None)

    if form.endswith('unsigned') and template in SIGNED_ONLY:
        assert response.status_code in (401, 404)   # 401 under secure mode, before the route runs
        return
    if form == 'secure, unsigned' and response.status_code == 401:
        return   # refused outright: Lemmy retries signed, as its own actor (tests/test_ap_security_instance_signers.py)
    assert response.status_code == 200, response.get_data(as_text=True)[:300]
    refusals, losses = check(response.get_json(), kind, contract('lemmy'))
    assert not refusals, f'Lemmy 0.19 refuses {path} ({form}) as a {kind}: {refusals}'
    assert not losses, f'Lemmy 0.19 drops these fields of {path} ({form}): {losses}'
