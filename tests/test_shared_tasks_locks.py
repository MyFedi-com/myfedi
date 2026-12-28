"""The ActivityPub Lock senders: `lock_post`, `lock_post_reply` and their two unlock twins, which send an Undo.

The tests read the JSON body that respx captured. Assertions on `@context` count only for nested objects: `post_request`
adds a missing one to the outer object, never to an inner one.

A delivery from a local community needs a follower: an instance with an inbox and a member of the community
(`_follower`). The tests that expect nothing to be sent still create one, but no route, because `http_mock` fails when a
registered route is never called. They count `ActivityPubLog` rows: `post_request` writes one for every delivery it
attempts.
"""

import json
import socket
from types import SimpleNamespace

import pytest
from sqlalchemy.orm.exc import NoResultFound

from app import db
from app.models import ActivityPubLog
from app.shared.tasks.locks import (
    lock_post, lock_post_reply, unlock_post, unlock_post_reply,
)
from tests.factories import (
    make_banned_instance, make_community, make_community_member,
    make_instance, make_instance_block, make_post, make_post_reply, make_user,
)

PEER_INBOX = 'https://peer.example/inbox'
OTHER_INBOX = 'https://other.example/inbox'

_REAL_GETADDRINFO = socket.getaddrinfo

# Any globally routable address will do: signing refuses the others.
_EXAMPLE_TLD_ADDRESS = '93.184.216.34'


def _seed(local_community=True, with_keys=False):
    """The moderator who locks (`user`), an author, a community, a post and a reply, committed.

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


def _follower(s, http_mock, inbox=PEER_INBOX, domain='follower.example'):
    """Add a remote instance that follows the community and return (route, instance). `following_instances()` finds it
    only because one of its users is a member.
    """
    inst = make_instance(domain, software='lemmy')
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


def test_lock_post_announces_to_a_following_instance(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    lock_post(None, s.user.id, s.post.id)

    announce = _sent_activity(route)
    assert announce['type'] == 'Announce'
    assert announce['object']['type'] == 'Lock'
    assert announce['object']['object'] == s.post.public_url()
    assert announce['actor'] == s.community.public_url()


def test_lock_post_reply_sends_a_lock_to_a_remote_community(db_session, http_mock):
    """The object must be the reply's URL, not the post's: all four tasks share one sender."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    lock_post_reply(None, s.user.id, s.reply.id)

    lock = _sent_activity(route)
    assert lock['type'] == 'Lock'
    assert lock['object'] == s.reply.public_url()
    assert lock['object'] != s.post.public_url()


def test_a_local_only_community_sends_no_lock(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    s.community.local_only = True
    db.session.commit()

    lock_post(None, s.user.id, s.post.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_an_offline_community_instance_sends_no_lock(db_session, http_mock):
    """The community's own instance, not a follower's."""
    s = _seed(with_keys=True)
    _make_deliverable(s, online=False)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    db.session.commit()

    lock_post(None, s.user.id, s.post.id)

    assert db.session.query(ActivityPubLog).count() == 0


def _recording_task_session(monkeypatch):
    """Make `get_task_session` return a real Session that records `rollback` and `close`, in order, in the returned
    object's `calls`.

    The patch is on the locks module, which imports the name: a patch of `app.utils` would record nothing.
    """
    from app import db as _db
    from sqlalchemy.orm import Session as _Session
    import app.shared.tasks.locks as locks_module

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

    monkeypatch.setattr(locks_module, 'get_task_session', _make)
    return record


def test_a_missing_post_raises_AttributeError_and_rolls_back(
        db_session, monkeypatch):
    """Posts are looked up with `.get()`, which returns None, so the error comes later, from the shared sender. The
    recorded order shows that the session is rolled back and then closed.
    """
    s = _seed()
    record = _recording_task_session(monkeypatch)

    with pytest.raises(AttributeError):
        lock_post(None, s.user.id, s.post.id + 1000)

    assert record.calls == ['rollback', 'close']


def test_a_missing_post_on_the_unlock_path_also_raises_AttributeError(
        db_session, monkeypatch):
    s = _seed()
    record = _recording_task_session(monkeypatch)

    with pytest.raises(AttributeError):
        unlock_post(None, s.user.id, s.post.id + 1000)

    assert record.calls == ['rollback', 'close']


def test_a_missing_reply_raises_NoResultFound_and_rolls_back(
        db_session, monkeypatch):
    """Replies are looked up with `.one()`, which raises at once."""
    s = _seed()
    record = _recording_task_session(monkeypatch)

    with pytest.raises(NoResultFound):
        lock_post_reply(None, s.user.id, s.reply.id + 1000)

    assert record.calls == ['rollback', 'close']


def test_a_missing_reply_on_the_unlock_path_also_raises_NoResultFound(
        db_session, monkeypatch):
    s = _seed()
    record = _recording_task_session(monkeypatch)

    with pytest.raises(NoResultFound):
        unlock_post_reply(None, s.user.id, s.reply.id + 1000)

    assert record.calls == ['rollback', 'close']


def test_lock_post_closes_the_session_on_the_happy_path(
        db_session, http_mock, monkeypatch):
    """Without this, a session closed only after an error would pass."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    _follower(s, http_mock)
    record = _recording_task_session(monkeypatch)

    lock_post(None, s.user.id, s.post.id)

    assert record.calls == ['close']


def test_a_private_community_sends_no_lock(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    s.community.private = True
    db.session.commit()

    lock_post(None, s.user.id, s.post.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_the_announce_carries_a_top_level_context_and_a_bare_lock(
        db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    lock_post(None, s.user.id, s.post.id)

    announce = _sent_activity(route)
    assert '@context' in announce
    assert '@context' not in announce['object']
    assert announce['object']['type'] == 'Lock'


def test_the_undo_announce_nests_a_context_free_undo_around_a_context_free_lock(
        db_session, http_mock):
    """`@context` is removed from the Lock and from the Undo in separate steps, so both are checked."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    unlock_post(None, s.user.id, s.post.id)

    announce = _sent_activity(route)
    assert '@context' in announce
    assert announce['object']['type'] == 'Undo'
    assert '@context' not in announce['object']
    assert '@context' not in announce['object']['object']
    assert announce['object']['object']['type'] == 'Lock'


def test_a_remote_lock_keeps_its_context(db_session, http_mock):
    """A bare Lock, not an Announce. The `@context` proves little: `post_request` would add a missing one."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    lock_post(None, s.user.id, s.post.id)

    lock = _sent_activity(route)
    assert lock['type'] == 'Lock'
    assert '@context' in lock


def test_a_remote_undo_wraps_a_context_free_lock(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    unlock_post(None, s.user.id, s.post.id)

    undo = _sent_activity(route)
    assert undo['type'] == 'Undo'
    assert undo['object']['type'] == 'Lock'
    assert '@context' not in undo['object']


def test_unlock_post_reply_sends_an_undo_to_a_remote_community(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    unlock_post_reply(None, s.user.id, s.reply.id)

    undo = _sent_activity(route)
    assert undo['type'] == 'Undo'
    assert undo['object']['type'] == 'Lock'
    assert undo['object']['object'] == s.reply.public_url()
    assert '@context' not in undo['object']


def test_the_announce_addresses_the_communitys_followers(db_session, http_mock):
    """The Announce is addressed to the followers, while the Lock inside it keeps the community as its `cc`."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    s.community.ap_followers_url = 'https://test.piefed.local/c/c1/followers'
    db.session.commit()

    lock_post(None, s.user.id, s.post.id)

    announce = _sent_activity(route)
    assert announce['cc'] == ['https://test.piefed.local/c/c1/followers']
    assert announce['object']['cc'] == [s.community.public_url()]


def test_an_instance_without_an_inbox_is_skipped_and_the_loop_continues(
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

    lock_post(None, s.user.id, s.post.id)

    assert _delivered_inboxes(route) == {OTHER_INBOX}
    assert len(route.calls) == 1
    assert db.session.query(ActivityPubLog).count() == 1


def test_a_blocked_instance_is_skipped_and_the_loop_continues(
        db_session, http_mock):
    """The row count shows that nothing was tried at the blocked instance: `http_mock` records no request that has no
    route, but the attempt stores a row. The blocked instance is created first, for the reason given in
    `test_an_instance_without_an_inbox_is_skipped_and_the_loop_continues`.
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

    lock_post(None, s.user.id, s.post.id)

    assert _delivered_inboxes(route) == {OTHER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_a_banned_instance_is_skipped_and_the_loop_continues(
        db_session, http_mock):
    """The ban is committed because `instance_banned` reads it in a session of its own. The banned instance is created
    first, for the reason given in `test_an_instance_without_an_inbox_is_skipped_and_the_loop_continues`.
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

    lock_post(None, s.user.id, s.post.id)

    assert _delivered_inboxes(route) == {OTHER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_two_followers_both_receive_the_announce(db_session, http_mock):
    """The calls are counted too, so that one instance getting the Announce twice is not missed."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    first, _f = _follower(s, http_mock, inbox=PEER_INBOX, domain='first.example')
    second, _sec = _follower(s, http_mock, inbox=OTHER_INBOX,
                             domain='second.example')

    lock_post(None, s.user.id, s.post.id)

    assert _delivered_inboxes(first, second) == {PEER_INBOX, OTHER_INBOX}
    assert len(first.calls) == 1
    assert len(second.calls) == 1
