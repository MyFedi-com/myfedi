"""The ActivityPub Flag senders: `report_post`, `report_reply`, `report_chat` and `report_person`.

The tests read the JSON body that respx captured, so they see what was really sent. To show that nothing was sent they
count `ActivityPubLog` rows: `post_request` writes one for every delivery it attempts, and it swallows the error respx
raises for an unregistered route. A test that expects no delivery registers no route, because `http_mock` fails when a
registered route is never called.

The recipient instances come from an unordered query, so delivered inboxes are compared as sets.
"""

import json
import socket
from types import SimpleNamespace

import pytest
from sqlalchemy.orm.exc import NoResultFound

from app import db
from app.models import ActivityPubLog
from app.shared.tasks.flags import report_chat, report_person, report_post, report_reply
from tests.factories import (
    make_community, make_instance, make_post, make_post_reply, make_user,
)

PEER_INBOX = 'https://peer.example/inbox'
OTHER_INBOX = 'https://other.example/inbox'

_REAL_GETADDRINFO = socket.getaddrinfo

# Any globally routable address will do: signing refuses the others.
_EXAMPLE_TLD_ADDRESS = '93.184.216.34'


def _seed(local_community=True, with_keys=False):
    """A local reporter (`user`), an author, a community, a post and a reply, committed.

    The local instance is created first because `make_community` hardcodes `instance_id=1`. `local_community=False` sets
    `ap_profile_id` as well as `ap_id`: with `ap_id` alone, `Community.is_local()` stays true.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    reporter = make_user(instance, 'reporter', local=True, with_keys=with_keys)
    author = make_user(instance, 'author', local=True)
    community = make_community('c1')
    post = make_post(community, author, ap_id='https://test.piefed.local/post/1')
    reply = make_post_reply(post, author, body='a reply')
    if not local_community:
        community.ap_id = 'c1@peer.example'
        community.ap_profile_id = 'https://peer.example/c/c1'
        community.ap_public_url = 'https://peer.example/c/c1'
        community.ap_domain = 'peer.example'
    db.session.commit()
    return SimpleNamespace(instance=instance, user=reporter, author=author,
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
    """Put the community on a peer Instance, online or not, which decides whether a report is sent at all."""
    peer = _peer()
    if not online:
        peer.dormant = True
        peer.gone_forever = True
    s.community.instance_id = peer.id
    db.session.commit()
    return peer


def _reporting_instance(s, http_mock, inbox=PEER_INBOX, domain='recipient.example'):
    """Create the instance that receives the report and return (route, instance id).

    A report goes to the instances named in `instance_ids`, not to the community's own. A delivery also needs
    `_make_deliverable(s)` and `_seed(with_keys=True)`.
    """
    recipient = make_instance(domain, software='lemmy')
    recipient.inbox = inbox
    db.session.commit()
    return http_mock.post(inbox).respond(200, json={}), recipient.id


def _sent_activity(route, index=-1):
    """The JSON body of the request `route` captured, by default the most recent."""
    return json.loads(route.calls[index].request.content)


def _delivered_inboxes(*routes):
    """The set of inboxes that received a request."""
    return {str(r.calls[i].request.url) for r in routes for i in range(len(r.calls))}


def test_a_local_only_community_sends_no_flag(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    recipient = make_instance('recipient.example', software='lemmy')
    recipient.inbox = PEER_INBOX
    s.community.local_only = True
    db.session.commit()

    report_post(None, s.user.id, s.post.id, 'spam', [recipient.id])

    assert db.session.query(ActivityPubLog).count() == 0


def test_an_offline_community_instance_sends_no_flag(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s, online=False)
    recipient = make_instance('recipient.example', software='lemmy')
    recipient.inbox = PEER_INBOX
    db.session.commit()

    report_post(None, s.user.id, s.post.id, 'spam', [recipient.id])

    assert db.session.query(ActivityPubLog).count() == 0


def test_report_post_delivers_a_flag_to_the_named_instance(
        db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, recipient_id = _reporting_instance(s, http_mock)

    report_post(None, s.user.id, s.post.id, 'spam', [recipient_id])

    flag = _sent_activity(route)
    assert flag['type'] == 'Flag'
    assert flag['summary'] == 'spam'
    assert flag['object'] == s.post.public_url()
    assert flag['actor'] == s.user.public_url()


def test_a_private_community_sends_no_flag(db_session, http_mock):
    """A report about content in a private community must not leave the server."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    recipient = make_instance('recipient.example', software='lemmy')
    recipient.inbox = PEER_INBOX
    s.community.private = True
    db.session.commit()

    report_post(None, s.user.id, s.post.id, 'spam', [recipient.id])

    assert db.session.query(ActivityPubLog).count() == 0


def test_report_reply_delivers_a_flag_naming_the_reply(db_session, http_mock):
    """The object must be the reply's URL, not the post's: both tasks share one sender."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, recipient_id = _reporting_instance(s, http_mock)

    report_reply(None, s.user.id, s.reply.id, 'abuse', [recipient_id])

    flag = _sent_activity(route)
    assert flag['type'] == 'Flag'
    assert flag['object'] == s.reply.public_url()
    assert flag['object'] != s.post.public_url()


def _recording_task_session(monkeypatch):
    """Make `get_task_session` return a real Session that records `rollback` and `close`, in order, in the returned
    object's `calls`.

    The patch is on the flags module, which imports the name: a patch of `app.utils` would record nothing.
    """
    from app import db as _db
    from sqlalchemy.orm import Session as _Session
    import app.shared.tasks.flags as flags_module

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

    monkeypatch.setattr(flags_module, 'get_task_session', _make)
    return record


def test_a_missing_reply_raises_NoResultFound_and_rolls_back(
        db_session, monkeypatch):
    """`report_reply` looks its row up with `.one()`, which raises at once. The recorded order shows that the session is
    rolled back and then closed.
    """
    s = _seed()
    record = _recording_task_session(monkeypatch)

    with pytest.raises(NoResultFound):
        report_reply(None, s.user.id, s.reply.id + 1000, 'spam', [])

    assert record.calls == ['rollback', 'close']


def test_a_missing_post_raises_AttributeError_and_rolls_back(
        db_session, monkeypatch):
    """`report_post` looks its row up with `.get()`, which returns None, so the error comes later than in `report_reply`
    and has another type.
    """
    s = _seed()
    record = _recording_task_session(monkeypatch)

    with pytest.raises(AttributeError):
        report_post(None, s.user.id, s.post.id + 1000, 'spam', [])

    assert record.calls == ['rollback', 'close']


def test_report_reply_closes_the_session_on_the_happy_path(
        db_session, http_mock, monkeypatch):
    """Without this, a session closed only after an error would pass."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, recipient_id = _reporting_instance(s, http_mock)
    record = _recording_task_session(monkeypatch)

    report_reply(None, s.user.id, s.reply.id, 'spam', [recipient_id])

    assert record.calls == ['close']


def test_report_post_closes_the_session_on_the_happy_path(
        db_session, http_mock, monkeypatch):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, recipient_id = _reporting_instance(s, http_mock)
    record = _recording_task_session(monkeypatch)

    report_post(None, s.user.id, s.post.id, 'spam', [recipient_id])

    assert record.calls == ['close']


def test_only_the_named_instances_receive_the_flag(db_session, http_mock):
    """The row count is the proof: a delivery to the unnamed instance would end as a second, failed row."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, named_id = _reporting_instance(s, http_mock)
    unnamed = make_instance('unnamed.example', software='lemmy')
    unnamed.inbox = OTHER_INBOX
    db.session.commit()

    report_post(None, s.user.id, s.post.id, 'spam', [named_id])

    assert _delivered_inboxes(route) == {PEER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


@pytest.mark.parametrize('column', ['dormant', 'gone_forever'])
def test_a_dormant_or_gone_instance_is_not_sent_the_flag(db_session, http_mock, column):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    dead = make_instance('dead.example', software='lemmy')
    dead.inbox = OTHER_INBOX
    setattr(dead, column, True)
    db.session.commit()

    report_post(None, s.user.id, s.post.id, 'spam', [dead.id])

    assert db.session.query(ActivityPubLog).count() == 0


def test_an_instance_without_an_inbox_is_skipped(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inboxless = make_instance('inboxless.example', software='lemmy')
    inboxless.inbox = None
    db.session.commit()

    report_post(None, s.user.id, s.post.id, 'spam', [inboxless.id])

    assert db.session.query(ActivityPubLog).count() == 0


def test_the_loop_continues_past_an_instance_without_an_inbox(
        db_session, http_mock):
    """The skipped instance is created first, so that a loop which stopped at it would deliver nothing. That relies on
    Postgres returning a small table in id order: if it does not, this test misses that bug but never fails wrongly.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inboxless = make_instance('inboxless.example', software='lemmy')
    inboxless.inbox = None
    db.session.commit()
    route, good_id = _reporting_instance(s, http_mock)

    report_post(None, s.user.id, s.post.id, 'spam', [inboxless.id, good_id])

    assert _delivered_inboxes(route) == {PEER_INBOX}
    assert len(route.calls) == 1


def test_two_instances_with_inboxes_both_receive_the_flag(
        db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    first, default_id = _reporting_instance(s, http_mock)
    second, second_id = _reporting_instance(
        s, http_mock, inbox=OTHER_INBOX, domain='second.example')

    report_post(None, s.user.id, s.post.id, 'spam', [default_id, second_id])

    assert _delivered_inboxes(first, second) == {PEER_INBOX, OTHER_INBOX}
    assert len(first.calls) == 1
    assert len(second.calls) == 1


def test_the_flag_carries_a_top_level_context_and_the_community_audience(
        db_session, http_mock):
    """`@context` is not asserted: `post_request` adds one to any body without it, so its presence would prove nothing.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, recipient_id = _reporting_instance(s, http_mock)

    report_post(None, s.user.id, s.post.id, 'spam', [recipient_id])

    flag = _sent_activity(route)
    assert flag['audience'] == s.community.public_url()
    assert flag['to'] == [s.community.public_url()]
    assert flag['id'].startswith('https://test.piefed.local/activities/flag/')


def _chat_report_seed(inbox=PEER_INBOX):
    """A local reporter with keys and a remote reported member. Returns (reporter, reported, reported's instance)."""
    local = make_instance('test.piefed.local', software='piefed')
    reporter = make_user(local, 'chat-reporter', local=True, with_keys=True)
    peer = make_instance('peer.example', software='lemmy')
    peer.inbox = inbox
    reported = make_user(peer, 'chat-reported', local=False)
    db.session.commit()
    return reporter, reported, peer


def test_report_chat_flags_the_reported_member_and_their_messages(db_session, http_mock):
    """The Flag goes to the member's own instance and names their actor, then the messages."""
    reporter, reported, peer = _chat_report_seed()
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    report_chat(None, reporter.id, reported.id, ['https://test.piefed.local/message/9'], 'abuse')

    flag = _sent_activity(route)
    assert flag['type'] == 'Flag'
    assert flag['actor'] == reporter.public_url()
    assert flag['object'] == [reported.ap_profile_id or reported.public_url(),
                              'https://test.piefed.local/message/9']
    assert flag['summary'] == 'abuse'


def test_report_person_flags_the_person_alone_with_the_reason_where_each_peer_reads_it(db_session, http_mock):
    reporter, reported, peer = _chat_report_seed()
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    report_person(None, reporter.id, reported.id, 'Spam - a note')

    flag = _sent_activity(route)
    assert flag['object'] == [reported.public_url()] and flag['to'] == [reported.public_url()]
    assert flag['summary'] == flag['content'] == 'Spam - a note'


def test_report_chat_with_no_messages_sends_nothing(db_session, http_mock):
    reporter, reported, peer = _chat_report_seed()

    report_chat(None, reporter.id, reported.id, [], 'abuse')

    assert db.session.query(ActivityPubLog).count() == 0


@pytest.mark.parametrize('flag', ['no_inbox', 'dormant', 'gone_forever'])
def test_report_chat_to_an_undeliverable_instance_sends_nothing(db_session, http_mock, flag):
    reporter, reported, peer = _chat_report_seed()
    if flag == 'no_inbox':
        peer.inbox = None
    else:
        setattr(peer, flag, True)
    db.session.commit()

    report_chat(None, reporter.id, reported.id, ['https://test.piefed.local/message/9'], 'abuse')

    assert db.session.query(ActivityPubLog).count() == 0


def test_report_chat_rolls_back_and_re_raises_when_delivery_fails(db_session, monkeypatch):
    """The error must reach Celery, so that the task is recorded as failed."""
    import app.shared.tasks.flags as flags_module
    reporter, reported, peer = _chat_report_seed()
    events = []
    real_get_task_session = flags_module.get_task_session

    def spying_session():
        task_session = real_get_task_session()
        real_rollback, real_close = task_session.rollback, task_session.close
        task_session.rollback = lambda: events.append('rollback') or real_rollback()
        task_session.close = lambda: events.append('close') or real_close()
        return task_session

    def exploding_send(*args, **kwargs):
        raise RuntimeError('inbox exploded')

    monkeypatch.setattr(flags_module, 'get_task_session', spying_session)
    monkeypatch.setattr(flags_module, 'send_post_request', exploding_send)

    with pytest.raises(RuntimeError, match='inbox exploded'):
        report_chat(None, reporter.id, reported.id, ['https://test.piefed.local/message/9'], 'abuse')

    assert events == ['rollback', 'close']
