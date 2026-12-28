"""The ActivityPub vote senders: `vote_for_post`, `vote_for_reply` and `vote_for_poll`.

A vote on a post or reply in a local community reaches its followers in one of three ways. A PieFed or Pylova instance
gets an `ActivityBatch` row to be sent later. Any other gets the Announce through Redis when `NOTIF_SERVER` is set, and
a direct request when it is not. A poll vote is always a direct request. A vote in a remote community goes to that
community's inbox.

The tests read the JSON body that respx captured. To show that nothing was sent most count `ActivityPubLog` rows:
`post_request` writes one for every delivery it attempts, and it swallows the error respx raises for an unregistered
route. A test that expects no delivery registers no route for it, because `http_mock` fails when a
registered route is never called.
"""

import json
import socket
from types import SimpleNamespace

import pytest
from flask import current_app

from app import db
from app.constants import VISIBILITY_FOLLOWERS
from app.models import ActivityBatch, ActivityPubLog, PostReplyVote, PostVote, SiteDomain
from app.shared.tasks.likes import vote_for_poll, vote_for_post, vote_for_reply
from app.storefront import clear_domain_cache
from tests.factories import (
    make_banned_instance, make_community, make_community_ban,
    make_community_member, make_instance, make_instance_block, make_poll,
    make_poll_choice, make_post, make_post_reply, make_user,
)

PEER_INBOX = 'https://peer.example/inbox'
OTHER_INBOX = 'https://other.example/inbox'

_REAL_GETADDRINFO = socket.getaddrinfo
_EXAMPLE_TLD_ADDRESS = '93.184.216.34'


def _seed(local_community=True, with_keys=False):
    """The voter (`user`), an author, a community, a post and a reply, committed.

    The local instance is created first because `make_community` hardcodes `instance_id=1`. `local_community=False` sets
    `ap_profile_id` as well as `ap_id`: with `ap_id` alone, `Community.is_local()` stays true.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'themod', local=True, with_keys=with_keys)
    author = make_user(instance, 'author', local=True)
    community = make_community('c1')
    if with_keys:
        community.private_key = user.private_key
        community.public_key = user.public_key
    post = make_post(community, author, ap_id='https://test.piefed.local/post/1')
    reply = make_post_reply(post, author, body='a reply')
    if not local_community:
        community.ap_id = 'c1@peer.example'
        community.ap_profile_id = 'https://peer.example/c/c1'
        community.ap_public_url = 'https://peer.example/c/c1'
        community.ap_inbox_url = PEER_INBOX
        community.ap_domain = 'peer.example'
    db.session.commit()
    return SimpleNamespace(instance=instance, user=user, author=author,
                           community=community, post=post, reply=reply)


def _peer(domain='peer.example', software='lemmy'):
    """A remote Instance. Call it after `_seed()`, which needs instance id 1."""
    return make_instance(domain, software=software)


def _getaddrinfo_without_the_network(host, *args, **kwargs):
    """`socket.getaddrinfo`, answering for `.example` hosts without a resolver."""
    if isinstance(host, str) and (host == 'example' or host.endswith('.example')):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '',
                 (_EXAMPLE_TLD_ADDRESS, 0))]
    return _REAL_GETADDRINFO(host, *args, **kwargs)


@pytest.fixture(autouse=True)
def _peer_example_resolves_without_a_resolver(monkeypatch):
    """Keep signing off the machine's DNS resolver. Signing resolves the inbox host, and a resolver that answers unknown
    names with a wildcard address would make these tests fail.
    """
    monkeypatch.setattr(socket, 'getaddrinfo', _getaddrinfo_without_the_network)


def _make_deliverable(s, online=True):
    """Move the community onto a new peer Instance, online or not, and return that instance. Nothing is sent for a
    community whose own instance is offline.
    """
    peer = _peer()
    if not online:
        peer.dormant = True
        peer.gone_forever = True
    s.community.instance_id = peer.id
    db.session.commit()
    return peer


def _follower(s, http_mock, inbox=PEER_INBOX, domain='follower.example',
              software='lemmy'):
    """Add a remote instance that follows the community and return (route, instance). `following_instances()` finds it
    only because one of its users is a member.

    Keep the default `software` to get a request: PieFed and Pylova instances get a batch row.
    """
    inst = make_instance(domain, software=software)
    inst.inbox = inbox
    member_user = make_user(inst, f'member_{domain.split(".")[0]}')
    make_community_member(member_user, s.community)
    db.session.commit()
    return http_mock.post(inbox).respond(200, json={}), inst


def _sent_activity(route, index=-1):
    """The JSON body of the request `route` captured, by default the most recent."""
    return json.loads(route.calls[index].request.content)


def _delivered_inboxes(*routes):
    """The set of inboxes that received a request: the followers come from an unordered query."""
    return {str(r.calls[i].request.url) for r in routes for i in range(len(r.calls))}


def test_vote_for_post_announces_a_like_to_a_following_instance(
        db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    announce = _sent_activity(route)
    assert announce['type'] == 'Announce'
    assert announce['object']['type'] == 'Like'
    assert announce['object']['object'] == s.post.public_url()


def test_vote_for_reply_announces_a_dislike_naming_the_reply(
        db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    vote_for_reply(None, s.user.id, s.reply.id, None, 'downvote')

    announce = _sent_activity(route)
    assert announce['object']['type'] == 'Dislike'
    assert announce['object']['object'] == s.reply.public_url()


def test_federate_false_loads_the_post_and_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote', federate=False)

    assert db.session.query(ActivityPubLog).count() == 0


def test_federate_false_on_the_reply_wrapper_also_sends_nothing(
        db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    db.session.commit()

    vote_for_reply(None, s.user.id, s.reply.id, None, 'upvote', federate=False)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_local_only_community_sends_no_vote(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    s.community.local_only = True
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert db.session.query(ActivityPubLog).count() == 0


def test_an_offline_community_instance_sends_no_vote(db_session, http_mock):
    """The community's own instance, not a follower's."""
    s = _seed(with_keys=True)
    _make_deliverable(s, online=False)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_private_community_sends_no_vote(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    s.community.private = True
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_user_banned_from_the_community_sends_no_vote(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    make_community_ban(s.user, s.community)
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_blocked_remote_community_sends_no_vote(db_session, http_mock):
    """The voter's own block of the instance."""
    s = _seed(local_community=False, with_keys=True)
    peer = _make_deliverable(s)
    make_instance_block(s.user, peer)
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_banned_remote_community_sends_no_vote(db_session, http_mock):
    """The site-wide ban."""
    s = _seed(local_community=False, with_keys=True)
    peer = _make_deliverable(s)
    make_banned_instance(peer.domain)
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert db.session.query(ActivityPubLog).count() == 0


def test_an_emoji_vote_carries_its_content(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote', emoji='\N{PARTY POPPER}')

    announce = _sent_activity(route)
    assert announce['object']['content'] == '\N{PARTY POPPER}'


def test_a_custom_emoji_vote_carries_its_emoji_tag(db_session, http_mock):
    """FEP-c0e0: a peer that does not hold the emoji can draw it (C2S stage 33, E5)."""
    from app.models import Emoji
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    db.session.add(Emoji(token=':blobcat:',  # noqa: S106 - an emoji's shortcode, not a secret
                         url='https://emoji.example/blobcat.png', category='custom', aliases='', instance_id=1))
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote', emoji=':blobcat:')

    liked = _sent_activity(route)['object']
    assert liked['content'] == ':blobcat:'
    assert liked['tag'] == [{'type': 'Emoji', 'name': ':blobcat:',
                             'icon': {'type': 'Image', 'mediaType': 'image/png',
                                      'url': 'https://emoji.example/blobcat.png'}}]


def test_an_unknown_custom_emoji_vote_carries_no_tag(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote', emoji=':nosuch:')

    assert 'tag' not in _sent_activity(route)['object']


def test_a_vote_without_an_emoji_omits_content(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    announce = _sent_activity(route)
    assert 'content' not in announce['object']


def test_undoing_a_vote_wraps_a_context_free_copy(db_session, http_mock):
    """`vote_to_undo` is the type of the vote being undone, not a flag.

    Only the missing inner `@context`s prove anything: `post_request` adds one to the outer object when it is missing.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    vote_for_post(None, s.user.id, s.post.id, 'Like', 'upvote')

    announce = _sent_activity(route)
    assert '@context' in announce
    assert announce['object']['type'] == 'Undo'
    assert '@context' not in announce['object']
    assert announce['object']['object']['type'] == 'Like'
    assert '@context' not in announce['object']['object']


def test_a_remote_community_receives_the_bare_vote(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    vote = _sent_activity(route)
    assert vote['type'] == 'Like'
    assert vote['audience'] == s.community.public_url()


def test_a_remote_community_receives_the_bare_undo(db_session, http_mock):
    """The missing inner `@context` is what proves something: `post_request` would add an outer one."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    vote_for_post(None, s.user.id, s.post.id, 'Like', 'upvote')

    undo = _sent_activity(route)
    assert undo['type'] == 'Undo'
    assert undo['object']['type'] == 'Like'
    assert '@context' not in undo['object']


def test_a_piefed_follower_is_batched_rather_than_sent(db_session, http_mock):
    """The batch holds the inner activity, not the Announce around it. The `ActivityPubLog` count shows that nothing was
    sent as well.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('piefed.example', software='piefed')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_piefed')
    make_community_member(member, s.community)
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    batches = db.session.query(ActivityBatch).all()
    assert len(batches) == 1
    assert batches[0].instance_id == inst.id
    assert batches[0].community_id == s.community.id
    assert batches[0].payload['type'] == 'Like'
    assert '@context' not in batches[0].payload
    assert db.session.query(ActivityPubLog).count() == 0


def test_a_pylova_follower_is_batched_too(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('pylova.example', software='pylova')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_pylova')
    make_community_member(member, s.community)
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert db.session.query(ActivityBatch).count() == 1


def test_a_notif_server_publishes_to_redis_instead_of_sending(
        db_session, http_mock, monkeypatch):
    """`redis_client` is looked up when the vote is published, so a double set on `app` is used. The list comparison is
    safe only with a single follower: their order is not fixed.
    """
    published = []

    class _Redis:
        def publish(self, channel, payload):
            published.append((channel, payload))

    monkeypatch.setattr('app.redis_client', _Redis())
    monkeypatch.setitem(current_app.config, 'NOTIF_SERVER', 'notifs.example')

    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert len(published) == 1
    channel, payload = published[0]
    assert channel == 'http_posts:activity'
    body = json.loads(payload)
    assert body['urls'] == [PEER_INBOX]
    assert json.loads(body['data'])['type'] == 'Announce'


def test_a_notif_server_never_gets_an_inbox_on_one_of_our_domains(db_session, http_mock, monkeypatch):
    """The Redis path has the same guard as `post_request`: an instance row that is not ours but names an inbox on one
    of our domains is left out, and the peer's inbox is still published.
    """
    published = []

    class _Redis:
        def publish(self, channel, payload):
            published.append((channel, payload))

    monkeypatch.setattr('app.redis_client', _Redis())
    monkeypatch.setitem(current_app.config, 'NOTIF_SERVER', 'notifs.example')
    db.session.add(SiteDomain(domain='shop.example'))
    db.session.commit()
    clear_domain_cache()

    s = _seed(with_keys=True)
    _make_deliverable(s)
    for domain, inbox in (('mirror.example', 'https://x@shop.example/inbox'), ('follower.example', PEER_INBOX)):
        inst = make_instance(domain, software='lemmy')
        inst.inbox = inbox
        make_community_member(make_user(inst, f'member_{domain[:6]}'), s.community)
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')
    clear_domain_cache()

    assert [json.loads(payload)['urls'] for _channel, payload in published] == [[PEER_INBOX]]


def test_no_notif_server_sends_directly(db_session, http_mock, monkeypatch):
    """`NOTIF_SERVER` is set, although empty is the default, so that the test holds if the default changes."""
    monkeypatch.setitem(current_app.config, 'NOTIF_SERVER', '')

    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert _delivered_inboxes(route) == {PEER_INBOX}


def test_a_follower_without_an_inbox_is_skipped_and_the_loop_continues(
        db_session, http_mock):
    """The row count shows that the instance was skipped: a send to a missing inbox makes no request, but it does write
    a row.

    The skipped instance is created first, so that a loop which stopped at it would deliver nothing. That relies on
    Postgres returning a small result in id order: if it does not, this test misses that bug but never fails wrongly.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    dud = make_instance('inboxless.example', software='lemmy')
    dud.inbox = None
    dud_member = make_user(dud, 'member_inboxless')
    make_community_member(dud_member, s.community)
    db.session.commit()
    route, _good = _follower(s, http_mock, inbox=OTHER_INBOX,
                             domain='good.example')

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert _delivered_inboxes(route) == {OTHER_INBOX}
    assert len(route.calls) == 1
    assert db.session.query(ActivityPubLog).count() == 1


def test_a_blocked_follower_is_skipped_and_the_loop_continues(
        db_session, http_mock):
    """The row count shows that nothing was tried at the blocked instance: `http_mock` records no request that has no
    route, but the attempt stores a row. The blocked instance is created first, for the reason given in
    `test_a_follower_without_an_inbox_is_skipped_and_the_loop_continues`.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    blocked = make_instance('blocked.example', software='lemmy')
    blocked.inbox = PEER_INBOX
    blocked_member = make_user(blocked, 'member_blocked')
    make_community_member(blocked_member, s.community)
    make_instance_block(s.user, blocked)
    db.session.commit()
    route, _good = _follower(s, http_mock, inbox=OTHER_INBOX,
                             domain='good.example')

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert _delivered_inboxes(route) == {OTHER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_a_poll_vote_announces_to_a_following_instance(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    make_poll(s.post)
    make_poll_choice(s.post, 'yes')
    route, _inst = _follower(s, http_mock)

    vote_for_poll(None, s.user.id, s.post.id, 'yes')

    announce = _sent_activity(route)
    assert announce['object']['type'] == 'PollVote'
    assert announce['object']['choice_text'] == 'yes'
    assert '@context' not in announce['object']


def test_a_remote_poll_vote_is_sent_bare(db_session, http_mock):
    """`@context` is not asserted: `post_request` adds one to any body without it."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    make_poll(s.post)
    make_poll_choice(s.post, 'yes')
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    vote_for_poll(None, s.user.id, s.post.id, 'yes')

    payload = _sent_activity(route)
    assert payload['type'] == 'PollVote'


def test_an_absent_post_votes_nowhere(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)

    vote_for_poll(None, s.user.id, s.post.id + 1000, 'yes')

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_poll_vote_in_a_private_community_federates_nowhere(
        db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    make_poll(s.post)
    make_poll_choice(s.post, 'yes')
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    s.community.private = True
    db.session.commit()

    vote_for_poll(None, s.user.id, s.post.id, 'yes')

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_poll_vote_in_a_local_only_community_federates_nowhere(
        db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    make_poll(s.post)
    make_poll_choice(s.post, 'yes')
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    s.community.local_only = True
    db.session.commit()

    vote_for_poll(None, s.user.id, s.post.id, 'yes')

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_poll_vote_to_an_offline_instance_federates_nowhere(
        db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s, online=False)
    make_poll(s.post)
    make_poll_choice(s.post, 'yes')
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    db.session.commit()

    vote_for_poll(None, s.user.id, s.post.id, 'yes')

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_poll_follower_without_an_inbox_is_skipped_and_the_loop_continues(
        db_session, http_mock):
    """`vote_for_poll` has a delivery loop of its own. The creation order and the row count matter as in
    `test_a_follower_without_an_inbox_is_skipped_and_the_loop_continues`.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    make_poll(s.post)
    make_poll_choice(s.post, 'yes')
    dud = make_instance('inboxless.example', software='lemmy')
    dud.inbox = None
    dud_member = make_user(dud, 'member_inboxless')
    make_community_member(dud_member, s.community)
    db.session.commit()
    route, _good = _follower(s, http_mock, inbox=OTHER_INBOX,
                             domain='good.example')

    vote_for_poll(None, s.user.id, s.post.id, 'yes')

    assert _delivered_inboxes(route) == {OTHER_INBOX}
    assert len(route.calls) == 1
    assert db.session.query(ActivityPubLog).count() == 1


def _recording_task_session(monkeypatch):
    """Make `get_task_session` return a real Session that records `rollback` and `close`, in order, in the returned
    object's `calls`.

    The patch is on the likes module, which imports the name: a patch of `app.utils` would record nothing. `send_vote`
    opens a session of its own inside its caller's, so a vote on a post or reply records both.
    """
    from app import db as _db
    from sqlalchemy.orm import Session as _Session
    import app.shared.tasks.likes as likes_module

    record = SimpleNamespace(calls=[])

    def _make():
        session = _Session(bind=_db.engine)
        real_rollback, real_close = session.rollback, session.close

        def rollback():
            record.calls.append('rollback')
            return real_rollback()

        def close():
            record.calls.append('close')
            return real_close()

        session.rollback = rollback
        session.close = close
        return session

    monkeypatch.setattr(likes_module, 'get_task_session', _make)
    return record


def test_a_database_failure_in_vote_for_poll_rolls_back_and_re_raises(
        db_session, http_mock, monkeypatch):
    """`execute` is made to fail, so the error comes from the first lookup in the task."""
    from app import db as _db
    from sqlalchemy.orm import Session as _Session
    import app.shared.tasks.likes as likes_module

    s = _seed(with_keys=True)
    _make_deliverable(s)
    calls = []

    def _make():
        session = _Session(bind=_db.engine)
        real_rollback, real_close = session.rollback, session.close

        def rollback():
            calls.append('rollback')
            return real_rollback()

        def close():
            calls.append('close')
            return real_close()

        def execute(*_args, **_kwargs):
            raise RuntimeError('database refused the query')

        session.rollback = rollback
        session.close = close
        session.execute = execute
        return session

    monkeypatch.setattr(likes_module, 'get_task_session', _make)

    with pytest.raises(RuntimeError):
        vote_for_poll(None, s.user.id, s.post.id, 'yes')

    assert calls == ['rollback', 'close']


def test_vote_for_poll_closes_its_session_on_the_happy_path(
        db_session, http_mock, monkeypatch):
    """Without this, a session closed only after an error would pass."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    make_poll(s.post)
    make_poll_choice(s.post, 'yes')
    _follower(s, http_mock)
    record = _recording_task_session(monkeypatch)

    vote_for_poll(None, s.user.id, s.post.id, 'yes')

    assert record.calls == ['close']


def test_a_failure_inside_send_vote_rolls_back_and_re_raises(
        db_session, http_mock, monkeypatch):
    """The post is looked up with `.get()`, so a missing one fails inside `send_vote`. That rolls back and closes its
    own session, then the task does the same with the outer one.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    record = _recording_task_session(monkeypatch)

    with pytest.raises(AttributeError):
        vote_for_post(None, s.user.id, s.post.id + 1000, None, 'upvote')

    assert record.calls == ['rollback', 'close', 'rollback', 'close']


def test_a_missing_reply_in_vote_for_reply_rolls_back_and_re_raises(
        db_session, http_mock, monkeypatch):
    """The reply is looked up with `.one()`, which fails before `send_vote` opens its own session, so only one is
    recorded.
    """
    from sqlalchemy.orm.exc import NoResultFound

    s = _seed(with_keys=True)
    _make_deliverable(s)
    record = _recording_task_session(monkeypatch)

    with pytest.raises(NoResultFound):
        vote_for_reply(None, s.user.id, s.reply.id + 1000, None, 'upvote')

    assert record.calls == ['rollback', 'close']


def test_a_banned_follower_is_skipped_and_the_loop_continues(
        db_session, http_mock):
    """The ban is committed because `instance_banned` reads it in a session of its own. The banned instance is created
    first, for the reason given in `test_a_follower_without_an_inbox_is_skipped_and_the_loop_continues`.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    banned = make_instance('banned.example', software='lemmy')
    banned.inbox = PEER_INBOX
    banned_member = make_user(banned, 'member_banned')
    make_community_member(banned_member, s.community)
    make_banned_instance('banned.example')
    db.session.commit()
    route, _good = _follower(s, http_mock, inbox=OTHER_INBOX,
                             domain='good.example')

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert _delivered_inboxes(route) == {OTHER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def _stored_vote(s, reply=False, effect=1.0):
    if reply:
        row = PostReplyVote(user_id=s.user.id, author_id=s.author.id, post_reply_id=s.reply.id, effect=effect)
    else:
        row = PostVote(user_id=s.user.id, author_id=s.author.id, post_id=s.post.id, effect=effect)
    db.session.add(row)
    db.session.commit()
    return row


def test_a_sent_like_marks_the_post_vote_federated(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    _follower(s, http_mock)
    row = _stored_vote(s)

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    db.session.refresh(row)
    assert row.federated_like is True


def test_a_sent_like_marks_the_reply_vote_federated(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    _follower(s, http_mock)
    row = _stored_vote(s, reply=True)

    vote_for_reply(None, s.user.id, s.reply.id, None, 'upvote')

    db.session.refresh(row)
    assert row.federated_like is True


def test_a_sent_undo_marks_the_vote_unfederated(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    _follower(s, http_mock)
    row = _stored_vote(s)
    row.federated_like = True
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, 'Like', 'upvote')

    db.session.refresh(row)
    assert row.federated_like is False


def test_an_early_return_leaves_the_vote_unmarked(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    s.community.local_only = True
    db.session.commit()
    row = _stored_vote(s)

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    db.session.refresh(row)
    assert row.federated_like is None


def test_a_vote_with_no_row_sends_without_crashing(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    vote_for_post(None, s.user.id, s.post.id, 'Like', 'upvote')

    assert route.called
    assert db.session.query(PostVote).count() == 0


@pytest.mark.parametrize('reply', [False, True])
def test_a_sent_dislike_marks_the_vote_not_a_federated_like(db_session, http_mock, reply):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    _follower(s, http_mock)
    row = _stored_vote(s, reply=reply, effect=-1.0)
    row.federated_like = True
    db.session.commit()

    if reply:
        vote_for_reply(None, s.user.id, s.reply.id, None, 'downvote')
    else:
        vote_for_post(None, s.user.id, s.post.id, None, 'downvote')

    db.session.refresh(row)
    assert row.federated_like is False


AUTHOR_INBOX = 'https://origin.example/users/origin/inbox'


def _remote_authored(s, http_mock, delivered=True, followed=True, **origin_flags):
    """A local community with a follower, and a post and reply by a user on origin.example. The author's inbox gets a
    route only when `delivered`, and the follower exists only when `followed`: a route that is never called fails the
    test. Returns (author_route, follower_route, origin).
    """
    _make_deliverable(s)
    follower_route = _follower(s, http_mock)[0] if followed else None
    origin = _peer('origin.example')
    for flag, value in origin_flags.items():
        setattr(origin, flag, value)
    author = make_user(origin, 'origin')
    s.post = make_post(s.community, author, ap_id='https://origin.example/post/1')
    s.reply = make_post_reply(s.post, author, body='a remote reply')
    db.session.commit()
    author_route = http_mock.post(AUTHOR_INBOX).respond(200, json={}) if delivered else None
    return author_route, follower_route, origin


@pytest.mark.parametrize('wrapper, target, vote_to_undo, direction, type', [
    (vote_for_post, 'post', None, 'upvote', 'Like'),
    (vote_for_post, 'post', None, 'downvote', 'Dislike'),
    (vote_for_reply, 'reply', None, 'upvote', 'Like'),
    (vote_for_post, 'post', 'Like', 'upvote', 'Undo'),
    (vote_for_reply, 'reply', 'Dislike', 'downvote', 'Undo'),
])
def test_a_remote_author_gets_the_vote_and_the_community_followers_still_get_the_announce(
        db_session, http_mock, wrapper, target, vote_to_undo, direction, type):
    s = _seed(with_keys=True)
    author_route, follower_route, _origin = _remote_authored(s, http_mock)
    obj = getattr(s, target)

    wrapper(None, s.user.id, obj.id, vote_to_undo, direction)

    direct = _sent_activity(author_route)
    announce = _sent_activity(follower_route)
    assert announce['type'] == 'Announce'
    assert direct['type'] == type
    assert '@context' in direct
    assert direct['id'] == announce['object']['id']  # the one activity, not two
    if vote_to_undo:
        assert '@context' not in direct['object']
        assert direct['object']['object'] == obj.public_url()
    else:
        assert direct['object'] == obj.public_url()


def test_a_local_author_gets_no_direct_vote(db_session, http_mock):
    """The one row is the follower's. This and the tests below count rows, not requests: a direct vote without a route
    makes no request that `http_mock` records, but the attempt stores a row.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    follower_route, _inst = _follower(s, http_mock)

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert _delivered_inboxes(follower_route) == {PEER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


@pytest.mark.parametrize('flag', ['dormant', 'gone_forever'])
def test_an_offline_author_instance_gets_no_direct_vote(db_session, http_mock, flag):
    s = _seed(with_keys=True)
    _author_route, follower_route, _origin = _remote_authored(s, http_mock, delivered=False, **{flag: True})

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert _delivered_inboxes(follower_route) == {PEER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_an_author_without_an_instance_row_gets_no_direct_vote_and_the_task_still_succeeds(db_session, http_mock):
    s = _seed(with_keys=True)
    _author_route, follower_route, _origin = _remote_authored(s, http_mock, delivered=False)
    s.post.author.instance_id = None
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert _delivered_inboxes(follower_route) == {PEER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


@pytest.mark.parametrize('hide', ['followers_only', 'private', 'local_only'])
def test_a_remote_authors_hidden_content_gets_no_direct_vote(db_session, http_mock, hide):
    s = _seed(with_keys=True)
    _remote_authored(s, http_mock, delivered=False, followed=False)
    if hide == 'followers_only':
        s.post.visibility = VISIBILITY_FOLLOWERS
    else:
        setattr(s.community, hide, True)
    db.session.commit()

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_banned_author_domain_gets_no_direct_vote(db_session, http_mock):
    s = _seed(with_keys=True)
    _author_route, follower_route, _origin = _remote_authored(s, http_mock, delivered=False)
    make_banned_instance('origin.example')

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert _delivered_inboxes(follower_route) == {PEER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_an_author_instance_the_voter_blocked_gets_no_direct_vote(db_session, http_mock):
    s = _seed(with_keys=True)
    _author_route, follower_route, origin = _remote_authored(s, http_mock, delivered=False)
    make_instance_block(s.user, origin)

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert _delivered_inboxes(follower_route) == {PEER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_a_notif_server_publishes_the_direct_vote_too(db_session, http_mock, monkeypatch):
    """With a notification server the vote to a remote author goes through Redis too, in a publish of its own: one batch
    carries one activity.
    """
    published = []

    class _Redis:
        def publish(self, channel, payload):
            published.append((channel, payload))

    monkeypatch.setattr('app.redis_client', _Redis())
    monkeypatch.setitem(current_app.config, 'NOTIF_SERVER', 'notifs.example')
    s = _seed(with_keys=True)
    _remote_authored(s, http_mock, delivered=False, followed=False)

    vote_for_post(None, s.user.id, s.post.id, None, 'upvote')

    assert db.session.query(ActivityPubLog).count() == 0
    assert [channel for channel, _payload in published] == ['http_posts:activity']
    body = json.loads(published[0][1])
    assert body['urls'] == [AUTHOR_INBOX]
    sent = json.loads(body['data'])
    assert sent['type'] == 'Like' and sent['object'] == s.post.public_url()
