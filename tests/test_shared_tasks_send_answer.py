"""`send_answer`, which tells other servers that a reply was chosen as the answer, or no longer is.

A community of ours sends an Announce to the instances that follow it. For a remote community, the bare activity goes to
its inbox. An undo wraps the ChooseAnswer in an Undo either way.

Only the outermost object may carry an `@context`. The tests check that the nested ones have none. That the outer one
has it proves little, because `post_request` adds one to any body without it.

`send_answer` opens a database session of its own, so rows must be committed first.
"""

import json
import socket
from types import SimpleNamespace

import pytest

from app import db
from app.models import ActivityPubLog
from app.shared.tasks.notes import choose_answer, send_answer, unchoose_answer
from tests.factories import (
    make_community, make_community_member, make_instance, make_post,
    make_post_reply, make_user,
)


def _seed(local_community=True, with_keys=False):
    """A local author, a community, a post and a reply, all committed.

    The local instance is created first because `make_community` hardcodes `instance_id=1`. `local_community=False` sets
    `ap_profile_id` as well as `ap_id`: with `ap_id` alone, `Community.is_local()` stays true.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'author', local=True, with_keys=with_keys)
    community = make_community('c1')
    post = make_post(community, user, ap_id='https://test.piefed.local/post/1')
    reply = make_post_reply(post, user, body='an answer')
    if not local_community:
        community.ap_id = 'c1@peer.example'
        community.ap_profile_id = 'https://peer.example/c/c1'
        community.ap_public_url = 'https://peer.example/c/c1'
        community.ap_followers_url = 'https://peer.example/c/c1/followers'
        community.ap_domain = 'peer.example'
    db.session.commit()
    return SimpleNamespace(instance=instance, user=user, community=community,
                           post=post, reply=reply)


def _peer(domain='peer.example', software='lemmy'):
    """A remote Instance. Call it after `_seed()`, which needs instance id 1."""
    return make_instance(domain, software=software)


def _send(s, is_undo=False):
    return send_answer(s.reply.id, s.user.id, is_undo)


PEER_INBOX = 'https://peer.example/c/c1/inbox'

_REAL_GETADDRINFO = socket.getaddrinfo

# Any public address will do.
_EXAMPLE_TLD_ADDRESS = '93.184.216.34'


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


def _make_deliverable(s, inbox=PEER_INBOX):
    """Give the community a remote instance and an inbox, without a route for it. `http_mock` fails a test whose route
    is never called, so the tests that expect no delivery use this alone.
    """
    s.community.instance_id = _peer().id
    s.community.ap_inbox_url = inbox
    db.session.commit()


def _remote_inbox(s, http_mock, inbox=PEER_INBOX):
    """Make the community deliverable and return the route its activities arrive at. It needs
    `_seed(local_community=False, with_keys=True)`.

    The tests read the request rather than record the call, because `send_answer` goes on changing the objects it
    builds.
    """
    _make_deliverable(s, inbox)
    return http_mock.post(inbox).respond(200, json={})


def _sent_activity(route, index=-1):
    """The JSON body of the request `route` captured, by default the most recent."""
    return json.loads(route.calls[index].request.content)


def _key_id_of(route, index=-1):
    """The `keyId` the request was signed with. It is the only sign of who signed, because nothing here verifies the
    signature.
    """
    return route.calls[index].request.headers['signature'].split('"')[1]


def _community_follower(s, http_mock=None, domain='fan.example',
                        member_name='fan', with_inbox=True, dormant=False):
    """A remote instance that follows the community through one member, and the route its deliveries arrive at.

    The community borrows the author's keys, which saves generating a second pair. `route` is None if the instance has
    no inbox.
    """
    assert s.user.private_key is not None, '_seed(with_keys=True) is required'
    s.community.private_key = s.user.private_key
    s.community.public_key = s.user.public_key
    instance = make_instance(domain, software='lemmy')
    instance.inbox = f'https://{domain}/inbox' if with_inbox else None
    instance.dormant = dormant
    member = make_user(instance, member_name, local=False)
    make_community_member(member, s.community)
    db.session.commit()
    route = (http_mock.post(instance.inbox).respond(200, json={})
             if http_mock is not None and with_inbox else None)
    return SimpleNamespace(instance=instance, member=member, route=route)


def test_a_remote_community_receives_the_bare_choose_answer(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    _send(s)

    assert route.called
    assert _sent_activity(route)['type'] == 'ChooseAnswer'


def test_a_local_only_community_does_not_federate_the_answer(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.local_only = True
    db.session.commit()

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_dormant_instance_does_not_receive_the_answer(db_session, http_mock):
    """It is the community's own instance that is offline here, not a follower's."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.instance.dormant = True
    db.session.commit()

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_private_community_does_not_federate_the_answer(db_session, http_mock):
    """`local_only` stays False, or the test would pass without the check for `private`."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.private = True
    db.session.commit()

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_the_remote_choose_carries_its_full_key_set_and_keeps_its_context(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    _send(s, is_undo=False)

    sent = _sent_activity(route)
    assert sent['type'] == 'ChooseAnswer'
    assert set(sent) == {'id', 'type', 'actor', 'object', '@context',
                         'audience', 'to', 'cc'}
    assert sent['actor'] == s.user.public_url()
    assert sent['object'] == s.reply.public_url()
    assert sent['audience'] == s.community.public_url()
    assert sent['to'] == ['https://www.w3.org/ns/activitystreams#Public']
    assert sent['cc'] == [s.community.public_url()]


def test_the_remote_undo_wraps_the_choose_and_strips_its_inner_context(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    _send(s, is_undo=True)

    sent = _sent_activity(route)
    assert sent['type'] == 'Undo'
    assert '@context' in sent
    assert sent['object']['type'] == 'ChooseAnswer'
    assert '@context' not in sent['object']
    assert sent['actor'] == s.user.public_url()
    assert sent['object']['object'] == s.reply.public_url()


def test_the_remote_delivery_is_signed_as_the_user(db_session, http_mock):
    """An Announce is signed by the community instead."""
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    _send(s)

    assert _key_id_of(route) == s.user.public_url() + '#main-key'


def test_a_local_community_announces_the_choose_to_a_following_instance(
        db_session, http_mock):
    s = _seed(with_keys=True)
    fan = _community_follower(s, http_mock)

    _send(s, is_undo=False)

    sent = _sent_activity(fan.route)
    assert sent['type'] == 'Announce'
    assert '@context' in sent
    assert sent['actor'] == s.community.public_url()
    assert sent['object']['type'] == 'ChooseAnswer'
    assert '@context' not in sent['object']
    assert sent['cc'] == [s.community.ap_followers_url]
    assert sent['object']['cc'] == [s.community.public_url()]


def test_a_local_community_announces_the_undo_and_strips_two_contexts(
        db_session, http_mock):
    """The only case with three levels, so two contexts have to go."""
    s = _seed(with_keys=True)
    fan = _community_follower(s, http_mock)

    _send(s, is_undo=True)

    sent = _sent_activity(fan.route)
    assert sent['type'] == 'Announce'
    assert '@context' in sent
    assert sent['object']['type'] == 'Undo'
    assert '@context' not in sent['object']
    assert sent['object']['object']['type'] == 'ChooseAnswer'
    assert '@context' not in sent['object']['object']


def test_the_announce_is_signed_as_the_community(db_session, http_mock):
    s = _seed(with_keys=True)
    fan = _community_follower(s, http_mock)

    _send(s)

    assert _key_id_of(fan.route) == s.community.public_url() + '#main-key'


def test_a_local_community_with_no_followers_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_following_instance_without_an_inbox_is_skipped(db_session, http_mock):
    """The log shows that nothing was tried: a send to a missing inbox makes no request, but it does write a row."""
    s = _seed(with_keys=True)
    _community_follower(s, http_mock, with_inbox=False)

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_one_following_instance_is_skipped_while_another_receives(
        db_session, http_mock, monkeypatch):
    """The skipped instance comes first, so a loop that stopped at it would deliver nothing. The query behind
    `following_instances` has no order, so the test sets one. It replaces the method on the class because `send_answer`
    loads its own copy of the community.
    """
    s = _seed(with_keys=True)
    mute = _community_follower(s, http_mock, domain='mute.example',
                        member_name='mute', with_inbox=False)
    good = _community_follower(s, http_mock, domain='fan.example',
                               member_name='fan')
    monkeypatch.setattr(type(s.community), 'following_instances',
                        lambda self, *a, **kw: [mute.instance, good.instance])

    _send(s)

    assert good.route.call_count == 1
    assert db.session.query(ActivityPubLog).count() == 1


def test_choose_answer_passes_is_undo_false(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    choose_answer(None, s.reply.id, s.user.id)

    assert _sent_activity(route)['type'] == 'ChooseAnswer'


def test_unchoose_answer_passes_is_undo_true(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    unchoose_answer(None, s.reply.id, s.user.id)

    assert _sent_activity(route)['type'] == 'Undo'


def _recording_task_session(monkeypatch):
    """Make `get_task_session` return a real Session that records `rollback` and `close`, in order, in the returned
    object's `calls`.

    The patch is on the notes module, which imports the name: a patch of `app.utils` would record nothing.
    """
    from app import db as _db
    from sqlalchemy.orm import Session as _Session
    import app.shared.tasks.notes as notes_module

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

    monkeypatch.setattr(notes_module, 'get_task_session', _make)
    return record


def test_a_missing_post_reply_rolls_back_and_re_raises(
        db_session, http_mock, monkeypatch):
    """The exception alone would look the same without the rollback, so the calls are recorded."""
    s = _seed(with_keys=True)
    record = _recording_task_session(monkeypatch)

    with pytest.raises(AttributeError):
        send_answer(s.reply.id + 1000, s.user.id, False)

    assert record.calls == ['rollback', 'close']


def test_send_answer_closes_the_session_on_the_happy_path(
        db_session, http_mock, monkeypatch):
    """Without this, a session closed only after an error would pass."""
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    record = _recording_task_session(monkeypatch)

    _send(s)

    assert record.calls == ['close']


def test_send_answer_runs_under_its_task_session(db_session, http_mock, monkeypatch):
    """Queries that go through `db.session`, such as the one for the following instances, must use the task's session
    too.
    """
    import app.shared.tasks.notes as notes_module
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    real_patch = notes_module.patch_db_session
    entered = []

    def recording_patch(session):
        entered.append(session)
        return real_patch(session)

    monkeypatch.setattr(notes_module, 'patch_db_session', recording_patch)

    _send(s)

    assert len(entered) == 1
    assert entered[0] is not db.session
