"""Telling other servers that a post was pinned or a moderator appointed (an AP Add), and the reverse (a Remove).

`app/shared/tasks/adds.py` and `removes.py` are the same file under different names, which
`test_the_twins_are_structurally_identical` checks. Even so, every test is written out once for each, so that a failure
names the function at fault.

Tests read the bytes that were sent, not the dict, because the code changes the dict afterwards. A delivery that fails
is not raised: `post_request` stores an `ActivityPubLog` row for every attempt, even one with no inbox to go to. So a
test that nothing was sent counts those rows.
"""

import json
import socket
from types import SimpleNamespace

import pytest

from app import db
from app.models import ActivityPubLog
from app.shared.tasks.adds import add_mod, add_object, sticky_post
from app.shared.tasks.removes import remove_mod, remove_object, unsticky_post
from tests.factories import (
    make_community, make_community_member, make_instance, make_post, make_user,
)

PEER_INBOX = 'https://peer.example/c/c1/inbox'
FEATURED_URL = 'https://test.piefed.local/c/c1/featured'
MODERATORS_URL = 'https://test.piefed.local/c/c1/moderators'

_REAL_GETADDRINFO = socket.getaddrinfo

# Any public address will do.
_EXAMPLE_TLD_ADDRESS = '93.184.216.34'


def _seed(local_community=True, with_keys=False):
    """A community with a post, its author and a user to appoint as moderator.

    It is made before any peer, because `make_community` uses instance 1. The two collection URLs, which are the target
    of an activity to a remote community, are set to different values so that a mix-up of the two shows. A remote
    community needs both `ap_id` and `ap_profile_id`, or it counts as local.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'author', local=True, with_keys=with_keys)
    community = make_community('c1')
    community.ap_featured_url = FEATURED_URL
    community.ap_moderators_url = MODERATORS_URL
    post = make_post(community, user, ap_id='https://test.piefed.local/post/1')
    mod = make_user(instance, 'themod', local=True)
    if not local_community:
        community.ap_id = 'c1@peer.example'
        community.ap_profile_id = 'https://peer.example/c/c1'
        community.ap_public_url = 'https://peer.example/c/c1'
        community.ap_followers_url = 'https://peer.example/c/c1/followers'
        community.ap_domain = 'peer.example'
    db.session.commit()
    return SimpleNamespace(instance=instance, user=user, community=community,
                           post=post, mod=mod)


def _peer(domain='peer.example', software='lemmy'):
    """A remote instance. Call it after `_seed()`, whose own instance must be the first."""
    return make_instance(domain, software=software)


def _getaddrinfo_without_the_network(host, *args, **kwargs):
    """`socket.getaddrinfo`, but with a fixed public address for `.example` hosts."""
    if isinstance(host, str) and (host == 'example' or host.endswith('.example')):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '',
                 (_EXAMPLE_TLD_ADDRESS, 0))]
    return _REAL_GETADDRINFO(host, *args, **kwargs)


@pytest.fixture(autouse=True)
def _peer_example_resolves_without_a_resolver(monkeypatch):
    """Keep delivery off the machine's DNS. A request is only sent to a public address, so a resolver that answers
    unknown names with an address of its own would fail these tests.
    """
    monkeypatch.setattr(socket, 'getaddrinfo', _getaddrinfo_without_the_network)


def _make_deliverable(s, inbox=PEER_INBOX):
    """Put the community on a remote instance and give it an inbox, without a route for it.

    For the tests that expect no delivery, which would fail on a route that is never called.
    """
    s.community.instance_id = _peer().id
    s.community.ap_inbox_url = inbox
    db.session.commit()


def _remote_inbox(s, http_mock, inbox=PEER_INBOX):
    """Give the community an inbox and return the route that receives what is sent there.

    The community must be remote, and the user needs keys to sign with: `_seed(local_community=False, with_keys=True)`.
    """
    _make_deliverable(s, inbox)
    return http_mock.post(inbox).respond(200, json={})


def _sent_activity(route, index=-1):
    """The activity in a request that `route` received, the latest by default."""
    return json.loads(route.calls[index].request.content)


def _key_id_of(route, index=-1):
    """The key a request says it was signed with, which is the only sign of who signed it: no signature is verified
    here.
    """
    return route.calls[index].request.headers['signature'].split('"')[1]


def _community_follower(s, http_mock=None, domain='fan.example',
                        member_name='fan', with_inbox=True):
    """A remote instance with a member of the community, so that the community announces to it. `route` is None if it
    has no inbox or no `http_mock` is given.

    The community borrows the author's keys, since only the declared key id is ever checked.
    """
    assert s.user.private_key is not None, '_seed(with_keys=True) is required'
    s.community.private_key = s.user.private_key
    s.community.public_key = s.user.public_key
    instance = make_instance(domain, software='lemmy')
    instance.inbox = f'https://{domain}/inbox' if with_inbox else None
    member = make_user(instance, member_name, local=False)
    make_community_member(member, s.community)
    db.session.commit()
    route = (http_mock.post(instance.inbox).respond(200, json={})
             if http_mock is not None and with_inbox else None)
    return SimpleNamespace(instance=instance, member=member, route=route)


def _recording_task_session(monkeypatch, module):
    """Record the calls to `rollback` and `close`, in order, on the real session that the task uses.

    `module` is `adds` or `removes`, each of which imported `get_task_session` under its own name.
    """
    from app import db as _db
    from sqlalchemy.orm import Session as _Session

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

    monkeypatch.setattr(module, 'get_task_session', _make)
    return record


def test_the_twins_are_structurally_identical(db_session):
    """The rest of this file relies on the two modules being alike, so that a change made to only one of them fails
    here.

    The text is compared after `removes.py` is given the names that `adds.py` uses. The lengths and the extents of the
    functions follow from that, but fail with a clearer message.
    """
    import ast
    import os
    import re

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    adds_path = os.path.join(root, 'app', 'shared', 'tasks', 'adds.py')
    removes_path = os.path.join(root, 'app', 'shared', 'tasks', 'removes.py')

    def source(path):
        with open(path, encoding='utf-8') as handle:
            return handle.read()

    def shape(src):
        return (
            len(src.splitlines()),
            [(n.lineno, n.end_lineno) for n in ast.parse(src).body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))],
        )

    def normalise(src):
        """`removes.py` with the names of `adds.py`. Line 24 is a sentence with the ordinary word "remove", the same in
        both.
        """
        out = []
        for number, line in enumerate(src.splitlines(keepends=True), start=1):
            line = re.sub(r'\bunsticky_post\b', 'sticky_post', line)
            line = re.sub(r'\bremove_([a-z]*)', r'add_\1', line)
            line = re.sub(r'\bRemove\b', 'Add', line)
            if number != 24:
                line = re.sub(r'\bremove\b', 'add', line)
            out.append(line)
        return ''.join(out)

    adds_src = source(adds_path)
    removes_src = source(removes_path)

    adds_lines, adds_extents = shape(adds_src)
    removes_lines, removes_extents = shape(removes_src)

    assert adds_lines == removes_lines == 106
    assert adds_extents == removes_extents == [(29, 40), (44, 55), (58, 106)]

    assert normalise(removes_src) == adds_src, (
        'the twins have DIVERGED beyond the four naming rules. Run the recipe '
        'at the end of this file to see the difference set, then decide '
        'whether the change belongs in both files or whether D318 no longer '
        'holds.'
    )


def test_a_remote_community_receives_the_bare_add(db_session, http_mock):
    """The collection URLs differ, without which no test of the target could fail."""
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    add_object(db.session, s.user.id, s.post)

    sent = _sent_activity(route)
    assert sent['type'] == 'Add'
    assert sent['target'] == FEATURED_URL
    assert FEATURED_URL != MODERATORS_URL


def test_a_remote_community_receives_the_bare_remove(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    remove_object(db.session, s.user.id, s.post)

    sent = _sent_activity(route)
    assert sent['type'] == 'Remove'
    assert sent['target'] == FEATURED_URL


def test_a_local_only_community_does_not_federate_the_add(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.local_only = True
    db.session.commit()

    add_object(db.session, s.user.id, s.post)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_local_only_community_does_not_federate_the_remove(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.local_only = True
    db.session.commit()

    remove_object(db.session, s.user.id, s.post)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_dormant_instance_does_not_receive_the_add(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.instance.dormant = True
    db.session.commit()

    add_object(db.session, s.user.id, s.post)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_dormant_instance_does_not_receive_the_remove(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.instance.dormant = True
    db.session.commit()

    remove_object(db.session, s.user.id, s.post)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_private_community_does_not_federate_the_add(db_session, http_mock):
    """`local_only` stays False, or it would be what stops the delivery. The community is remote because a local one
    with no followers sends nothing anyway.
    """
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.private = True
    db.session.commit()

    add_object(db.session, s.user.id, s.post)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_private_community_does_not_federate_the_remove(db_session, http_mock):
    """The same as the test above, for a Remove."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.private = True
    db.session.commit()

    remove_object(db.session, s.user.id, s.post)

    assert db.session.query(ActivityPubLog).count() == 0


def test_the_add_without_a_community_id_targets_the_featured_url(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    add_object(db.session, s.user.id, s.post)

    sent = _sent_activity(route)
    assert sent['target'] == FEATURED_URL
    assert set(sent) == {'id', 'type', 'actor', 'object', 'target',
                         '@context', 'audience', 'to', 'cc'}
    assert sent['actor'] == s.user.public_url()
    assert sent['object'] == s.post.public_url()
    assert sent['audience'] == s.community.public_url()
    assert sent['to'] == ['https://www.w3.org/ns/activitystreams#Public']
    assert sent['cc'] == [s.community.public_url()]


def test_the_add_with_a_community_id_targets_the_moderators_url(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    add_object(db.session, s.user.id, s.mod, s.community.id)

    sent = _sent_activity(route)
    assert sent['target'] == MODERATORS_URL
    assert sent['object'] == s.mod.public_url()


def test_the_remove_without_a_community_id_targets_the_featured_url(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    remove_object(db.session, s.user.id, s.post)

    sent = _sent_activity(route)
    assert sent['type'] == 'Remove'
    assert sent['target'] == FEATURED_URL
    assert sent['object'] == s.post.public_url()


def test_the_remove_with_a_community_id_targets_the_moderators_url(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    remove_object(db.session, s.user.id, s.mod, s.community.id)

    sent = _sent_activity(route)
    assert sent['type'] == 'Remove'
    assert sent['target'] == MODERATORS_URL
    assert sent['object'] == s.mod.public_url()


def test_the_remote_add_keeps_its_context_and_is_signed_as_the_user(
        db_session, http_mock):
    """An activity sent directly to a remote community is the user's own, unlike an Announce."""
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    add_object(db.session, s.user.id, s.post)

    assert '@context' in _sent_activity(route)
    assert _key_id_of(route) == s.user.public_url() + '#main-key'


def test_the_remote_remove_keeps_its_context_and_is_signed_as_the_user(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    remove_object(db.session, s.user.id, s.post)

    assert '@context' in _sent_activity(route)
    assert _key_id_of(route) == s.user.public_url() + '#main-key'


def test_a_local_community_announces_the_add_and_strips_its_inner_context(
        db_session, http_mock):
    """The Announce has its own context and is addressed to the followers, while the Add inside keeps its own `cc` and
    loses its context.
    """
    s = _seed(with_keys=True)
    fan = _community_follower(s, http_mock)

    add_object(db.session, s.user.id, s.post)

    sent = _sent_activity(fan.route)
    assert sent['type'] == 'Announce'
    assert '@context' in sent
    assert sent['actor'] == s.community.public_url()
    assert sent['object']['type'] == 'Add'
    assert '@context' not in sent['object']
    assert sent['cc'] == [s.community.ap_followers_url]
    assert sent['object']['cc'] == [s.community.public_url()]


def test_a_local_community_announces_the_remove_and_strips_its_inner_context(
        db_session, http_mock):
    """The same as the test above, for a Remove."""
    s = _seed(with_keys=True)
    fan = _community_follower(s, http_mock)

    remove_object(db.session, s.user.id, s.post)

    sent = _sent_activity(fan.route)
    assert sent['type'] == 'Announce'
    assert '@context' in sent
    assert sent['object']['type'] == 'Remove'
    assert '@context' not in sent['object']
    assert sent['cc'] == [s.community.ap_followers_url]
    assert sent['object']['cc'] == [s.community.public_url()]


def test_the_announced_add_is_signed_as_the_community(db_session, http_mock):
    """The Announce is the community's activity, though the Add inside it is the user's."""
    s = _seed(with_keys=True)
    fan = _community_follower(s, http_mock)

    add_object(db.session, s.user.id, s.post)

    assert _key_id_of(fan.route) == s.community.public_url() + '#main-key'


def test_the_announced_remove_is_signed_as_the_community(db_session, http_mock):
    s = _seed(with_keys=True)
    fan = _community_follower(s, http_mock)

    remove_object(db.session, s.user.id, s.post)

    assert _key_id_of(fan.route) == s.community.public_url() + '#main-key'


def test_a_local_community_with_no_followers_sends_no_add(db_session, http_mock):
    s = _seed(with_keys=True)

    add_object(db.session, s.user.id, s.post)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_local_community_with_no_followers_sends_no_remove(
        db_session, http_mock):
    s = _seed(with_keys=True)

    remove_object(db.session, s.user.id, s.post)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_following_instance_without_an_inbox_gets_no_add(db_session, http_mock):
    """An attempt with no inbox would still store a log row."""
    s = _seed(with_keys=True)
    _community_follower(s, http_mock, with_inbox=False)

    add_object(db.session, s.user.id, s.post)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_following_instance_without_an_inbox_gets_no_remove(
        db_session, http_mock):
    """An attempt with no inbox would still store a log row."""
    s = _seed(with_keys=True)
    _community_follower(s, http_mock, with_inbox=False)

    remove_object(db.session, s.user.id, s.post)

    assert db.session.query(ActivityPubLog).count() == 0


def test_one_instance_is_skipped_while_another_receives_the_add(
        db_session, http_mock, monkeypatch):
    """The second instance shows that the loop goes on after skipping one. The order is fixed here because the query has
    none.
    """
    s = _seed(with_keys=True)
    mute = _community_follower(s, http_mock, domain='mute.example',
                        member_name='mute', with_inbox=False)
    good = _community_follower(s, http_mock, domain='fan.example',
                               member_name='fan')
    monkeypatch.setattr(s.community, 'following_instances',
                        lambda *a, **kw: [mute.instance, good.instance])

    add_object(db.session, s.user.id, s.post)

    assert good.route.call_count == 1
    assert db.session.query(ActivityPubLog).count() == 1


def test_one_instance_is_skipped_while_another_receives_the_remove(
        db_session, http_mock, monkeypatch):
    """The same as the test above, for a Remove."""
    s = _seed(with_keys=True)
    mute = _community_follower(s, http_mock, domain='mute.example',
                        member_name='mute', with_inbox=False)
    good = _community_follower(s, http_mock, domain='fan.example',
                               member_name='fan')
    monkeypatch.setattr(s.community, 'following_instances',
                        lambda *a, **kw: [mute.instance, good.instance])

    remove_object(db.session, s.user.id, s.post)

    assert good.route.call_count == 1
    assert db.session.query(ActivityPubLog).count() == 1


def test_sticky_post_delivers_an_add_targeting_featured(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    sticky_post(None, s.user.id, s.post.id)

    sent = _sent_activity(route)
    assert sent['type'] == 'Add'
    assert sent['target'] == FEATURED_URL


def test_unsticky_post_delivers_a_remove_targeting_featured(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    unsticky_post(None, s.user.id, s.post.id)

    sent = _sent_activity(route)
    assert sent['type'] == 'Remove'
    assert sent['target'] == FEATURED_URL


def test_add_mod_delivers_an_add_targeting_moderators(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    add_mod(None, s.user.id, s.mod.id, s.community.id)

    sent = _sent_activity(route)
    assert sent['type'] == 'Add'
    assert sent['target'] == MODERATORS_URL
    assert sent['object'] == s.mod.public_url()


def test_remove_mod_delivers_a_remove_targeting_moderators(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    remove_mod(None, s.user.id, s.mod.id, s.community.id)

    sent = _sent_activity(route)
    assert sent['type'] == 'Remove'
    assert sent['target'] == MODERATORS_URL


def test_sticky_post_rolls_back_and_closes_on_a_missing_post(
        db_session, monkeypatch):
    """A missing post is None and fails later, on `None.community`."""
    import app.shared.tasks.adds as adds_module
    s = _seed()
    record = _recording_task_session(monkeypatch, adds_module)

    with pytest.raises(AttributeError):
        sticky_post(None, s.user.id, s.post.id + 1000)

    assert record.calls == ['rollback', 'close']


def test_unsticky_post_rolls_back_and_closes_on_a_missing_post(
        db_session, monkeypatch):
    import app.shared.tasks.removes as removes_module
    s = _seed()
    record = _recording_task_session(monkeypatch, removes_module)

    with pytest.raises(AttributeError):
        unsticky_post(None, s.user.id, s.post.id + 1000)

    assert record.calls == ['rollback', 'close']


def test_add_mod_rolls_back_and_closes_on_a_missing_mod(
        db_session, monkeypatch):
    """Unlike the post, a missing user fails in the query itself."""
    from sqlalchemy.exc import NoResultFound
    import app.shared.tasks.adds as adds_module
    s = _seed()
    record = _recording_task_session(monkeypatch, adds_module)

    with pytest.raises(NoResultFound):
        add_mod(None, s.user.id, s.mod.id + 1000, s.community.id)

    assert record.calls == ['rollback', 'close']


def test_remove_mod_rolls_back_and_closes_on_a_missing_mod(
        db_session, monkeypatch):
    from sqlalchemy.exc import NoResultFound
    import app.shared.tasks.removes as removes_module
    s = _seed()
    record = _recording_task_session(monkeypatch, removes_module)

    with pytest.raises(NoResultFound):
        remove_mod(None, s.user.id, s.mod.id + 1000, s.community.id)

    assert record.calls == ['rollback', 'close']


def test_add_object_raises_for_a_community_id_with_no_row(db_session):
    """The community may be deleted between queueing the task and running it."""
    from sqlalchemy.exc import NoResultFound
    s = _seed()

    with pytest.raises(NoResultFound):
        add_object(db.session, s.user.id, s.mod, s.community.id + 1000)


def test_remove_object_raises_for_a_community_id_with_no_row(db_session):
    """The same as the test above, for a Remove."""
    from sqlalchemy.exc import NoResultFound
    s = _seed()

    with pytest.raises(NoResultFound):
        remove_object(db.session, s.user.id, s.mod, s.community.id + 1000)


def test_sticky_post_closes_the_session_on_the_happy_path(
        db_session, http_mock, monkeypatch):
    """The control for the rollback tests: the session is closed without an error too, and not rolled back."""
    import app.shared.tasks.adds as adds_module
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    record = _recording_task_session(monkeypatch, adds_module)

    sticky_post(None, s.user.id, s.post.id)

    assert record.calls == ['close']


def test_unsticky_post_closes_the_session_on_the_happy_path(
        db_session, http_mock, monkeypatch):
    import app.shared.tasks.removes as removes_module
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    record = _recording_task_session(monkeypatch, removes_module)

    unsticky_post(None, s.user.id, s.post.id)

    assert record.calls == ['close']


# To see how the two modules differ when test_the_twins_are_structurally_identical fails, run this, which applies the
# same four rules as that test. It prints nothing while they match.
#
#   sed -e 's/\bunsticky_post\b/sticky_post/g' \
#       -e 's/\bremove_\([a-z]*\)/add_\1/g' \
#       -e 's/\bRemove\b/Add/g' \
#       -e '24!s/\bremove\b/add/g' \
#       app/shared/tasks/removes.py | diff - app/shared/tasks/adds.py
