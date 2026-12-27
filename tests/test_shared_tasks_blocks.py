"""Telling other servers about a ban or its reversal, from the whole site or from one community (an AP Block, or an Undo
of one).

A site ban goes to every online Lemmy, Mbin, PieFed or Pylova instance, with no membership needed. A community ban goes
to the community's own inbox if it is remote; if it is local, the community announces it to its followers' instances and
to the banned user's own.

A delivery that fails is not raised: `post_request` stores an `ActivityPubLog` row for every attempt, even one with no
inbox or to a route that isn't mocked. So a test that something was not sent counts those rows.
"""

import datetime
import json
import socket
from types import SimpleNamespace

import pytest

from app import db
from app.models import ActivityPubLog
from app.shared.tasks.blocks import (
    ban_from_community, ban_from_site, unban_from_community, unban_from_site,
)
from tests.factories import (
    make_community, make_community_member, make_instance, make_user,
)

PEER_INBOX = 'https://peer.example/inbox'
OTHER_INBOX = 'https://other.example/inbox'
LOCAL_INBOX = 'https://test.piefed.local/inbox'

_REAL_GETADDRINFO = socket.getaddrinfo
_EXAMPLE_TLD_ADDRESS = '93.184.216.34'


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


def _make_deliverable(s, online=True):
    """Put the community on a new remote instance, which it returns; with `online=False`, one that no longer answers."""
    peer = make_instance('follower-home.example', software='lemmy')
    if not online:
        peer.dormant = True
        peer.gone_forever = True
    s.community.instance_id = peer.id
    db.session.commit()
    return peer


def _sent_activity(route, index=-1):
    """The activity in a request that `route` received, the latest by default."""
    return json.loads(route.calls[index].request.content)


def _delivered_inboxes(*routes):
    """The inboxes that received a request, as a set because instances come in no fixed order."""
    return {str(r.calls[i].request.url) for r in routes for i in range(len(r.calls))}


def _key_id_of(route, index=-1):
    """The key a request says it was signed with, which is the only sign of whether the moderator or the community
    signed it: they share a key here and no signature is verified.
    """
    return route.calls[index].request.headers['signature'].split('"')[1]


def _recording_task_session(monkeypatch):
    """Record the calls to `rollback` and `close`, in order, on the real session that the task uses.

    It replaces the name in the `blocks` module, which imported `get_task_session` directly.
    """
    from app import db as _db
    from sqlalchemy.orm import Session as _Session
    import app.shared.tasks.blocks as blocks_module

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

    monkeypatch.setattr(blocks_module, 'get_task_session', _make)
    return record


def _seed(local_community=True, with_keys=False):
    """A community, the user to ban (`user`) and the moderator who bans them (`mod`).

    The moderator signs a site ban and one sent to a remote community; a local community signs its own Announce, so
    `with_keys=True` gives both a key.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    mod = make_user(instance, 'themod', local=True, with_keys=with_keys)
    user = make_user(instance, 'banned', local=True)
    community = make_community('c1')
    if with_keys:
        community.private_key = mod.private_key
        community.public_key = mod.public_key
    if not local_community:
        community.ap_id = 'c1@peer.example'
        community.ap_profile_id = 'https://peer.example/c/c1'
        community.ap_public_url = 'https://peer.example/c/c1'
        community.ap_inbox_url = PEER_INBOX
        community.ap_domain = 'peer.example'
    db.session.commit()
    return SimpleNamespace(instance=instance, user=user, mod=mod,
                           community=community)


def _follower(s, http_mock, inbox=PEER_INBOX, domain='follower.example'):
    """A remote instance with a member of the community, so that the community announces to it. Returns its route and
    the instance.
    """
    inst = make_instance(domain, software='lemmy')
    inst.inbox = inbox
    member_user = make_user(inst, f'member_{domain.split(".")[0]}')
    make_community_member(member_user, s.community)
    db.session.commit()
    return http_mock.post(inbox).respond(200, json={}), inst


def _site_instance(http_mock, domain='peer.example', software='lemmy',
                   inbox=PEER_INBOX):
    """A remote instance that a site ban is sent to, which needs no member in any community. Returns its route and the
    instance.
    """
    inst = make_instance(domain, software=software)
    inst.inbox = inbox
    db.session.commit()
    return http_mock.post(inbox).respond(200, json={}), inst


def test_ban_from_site_fans_out_to_every_non_mastodon_instance(
        db_session, http_mock):
    """A site ban is sent as it is, signed by the moderator, with no Announce around it."""
    s = _seed(with_keys=True)
    route, _inst = _site_instance(http_mock)

    ban_from_site(None, s.user.id, s.mod.id, None, 'spam', False)

    block = _sent_activity(route)
    assert block['type'] == 'Block'
    assert block['object'] == s.user.public_url()
    assert block['actor'] == s.mod.public_url()
    assert block['target'].endswith('/')
    assert block['audience'] == block['target']
    assert _key_id_of(route) == s.mod.public_url() + '#main-key'


def test_ban_from_community_announces_to_the_communitys_followers(
        db_session, http_mock):
    """The Announce is signed by the community, and the Block inside it has no context of its own."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    ban_from_community(None, s.user.id, s.mod.id, s.community.id, None, 'spam')

    announce = _sent_activity(route)
    assert announce['type'] == 'Announce'
    assert announce['object']['type'] == 'Block'
    assert '@context' not in announce['object']
    assert _key_id_of(route) == s.community.public_url() + '#main-key'


def test_a_local_only_community_ban_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    s.community.local_only = True
    db.session.commit()

    ban_from_community(None, s.user.id, s.mod.id, s.community.id, None, 'spam')

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_private_community_ban_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    s.community.private = True
    db.session.commit()

    ban_from_community(None, s.user.id, s.mod.id, s.community.id, None, 'spam')

    assert db.session.query(ActivityPubLog).count() == 0


def test_an_offline_community_instance_ban_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s, online=False)
    inst = make_instance('follower.example', software='lemmy')
    inst.inbox = PEER_INBOX
    member = make_user(inst, 'member_follower')
    make_community_member(member, s.community)
    db.session.commit()

    ban_from_community(None, s.user.id, s.mod.id, s.community.id, None, 'spam')

    assert db.session.query(ActivityPubLog).count() == 0


def test_unban_from_site_wraps_the_block_in_an_undo(db_session, http_mock):
    """Only the Block's missing context is checked: sending adds one to the outer activity if it has none."""
    s = _seed(with_keys=True)
    route, _inst = _site_instance(http_mock)

    unban_from_site(None, s.user.id, s.mod.id, None, 'appealed')

    undo = _sent_activity(route)
    assert undo['type'] == 'Undo'
    assert undo['object']['type'] == 'Block'
    assert '@context' not in undo['object']


def test_unban_from_community_announces_a_nested_undo(db_session, http_mock):
    """Only the Announce has a context, and neither of the activities nested in it."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    unban_from_community(None, s.user.id, s.mod.id, s.community.id, None, 'ok')

    announce = _sent_activity(route)
    assert announce['object']['type'] == 'Undo'
    assert '@context' not in announce['object']
    assert announce['object']['object']['type'] == 'Block'
    assert '@context' not in announce['object']['object']


def test_a_remote_community_ban_is_sent_direct(db_session, http_mock):
    """The moderator signs, and not the community: its own server announces the ban."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    ban_from_community(None, s.user.id, s.mod.id, s.community.id, None, 'spam')

    block = _sent_activity(route)
    assert block['type'] == 'Block'
    assert block['audience'] == s.community.public_url()
    assert _key_id_of(route) == s.mod.public_url() + '#main-key'


def test_a_mastodon_instance_receives_no_site_ban(db_session, http_mock):
    """The mastodon instance has no route, since one that is never called would fail the test. An attempt to send there
    would store a second log row.
    """
    s = _seed(with_keys=True)
    masto = make_instance('masto.example', software='mastodon')
    masto.inbox = OTHER_INBOX
    db.session.commit()
    route, _inst = _site_instance(http_mock)

    ban_from_site(None, s.user.id, s.mod.id, None, 'spam', False)

    assert _delivered_inboxes(route) == {PEER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_the_local_instance_receives_no_site_ban(db_session, http_mock):
    """The local instance is given an inbox, without which it would be skipped anyway."""
    s = _seed(with_keys=True)
    s.instance.inbox = LOCAL_INBOX
    db.session.commit()
    assert s.instance.id == 1
    route, _inst = _site_instance(http_mock)

    ban_from_site(None, s.user.id, s.mod.id, None, 'spam', False)

    assert _delivered_inboxes(route) == {PEER_INBOX}
    assert len(route.calls) == 1
    assert db.session.query(ActivityPubLog).count() == 1


def test_the_banned_users_own_instance_is_told_even_when_not_a_follower(
        db_session, http_mock):
    """The banned user may have been their instance's only follower of the community, and then it would not be told as
    one of the followers'.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    follower_route, _f = _follower(s, http_mock)
    home = make_instance('home.example', software='lemmy')
    home.inbox = OTHER_INBOX
    db.session.commit()
    s.user.instance_id = home.id
    db.session.commit()
    home_route = http_mock.post(OTHER_INBOX).respond(200, json={})

    ban_from_community(None, s.user.id, s.mod.id, s.community.id, None, 'spam')

    assert _delivered_inboxes(follower_route, home_route) == {PEER_INBOX,
                                                              OTHER_INBOX}
    assert _key_id_of(home_route) == s.community.public_url() + '#main-key'


def test_a_banned_user_with_no_instance_row_does_not_crash(
        db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _f = _follower(s, http_mock)
    s.user.instance_id = None
    db.session.commit()

    ban_from_community(None, s.user.id, s.mod.id, s.community.id, None, 'spam')

    assert _delivered_inboxes(route) == {PEER_INBOX}


def test_a_banned_users_instance_without_an_inbox_is_not_posted_to(
        db_session, http_mock):
    """An attempt with no inbox would make no request, but would store a second log row."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _f = _follower(s, http_mock)
    home = make_instance('home.example', software='lemmy')
    home.inbox = None
    db.session.commit()
    s.user.instance_id = home.id
    db.session.commit()

    ban_from_community(None, s.user.id, s.mod.id, s.community.id, None, 'spam')

    assert db.session.query(ActivityPubLog).count() == 1


def test_a_banned_users_offline_instance_is_not_posted_to(
        db_session, http_mock):
    """An attempt to send there would store a second log row."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _f = _follower(s, http_mock)
    home = make_instance('home.example', software='lemmy')
    home.inbox = OTHER_INBOX
    home.dormant = True
    home.gone_forever = True
    db.session.commit()
    s.user.instance_id = home.id
    db.session.commit()

    ban_from_community(None, s.user.id, s.mod.id, s.community.id, None, 'spam')

    assert db.session.query(ActivityPubLog).count() == 1


def test_a_null_expiry_becomes_the_year_2100(db_session, http_mock):
    """The activity always has an end, so a permanent ban is given a far-off one."""
    s = _seed(with_keys=True)
    route, _inst = _site_instance(http_mock)

    ban_from_site(None, s.user.id, s.mod.id, None, 'spam', False)

    block = _sent_activity(route)
    assert block['endTime'].startswith('2100-01-01')
    assert block['expires'] == block['endTime']


def test_an_explicit_expiry_is_used_unchanged(db_session, http_mock):
    """The control for the test above."""
    s = _seed(with_keys=True)
    route, _inst = _site_instance(http_mock)
    expiry = datetime.datetime(year=2030, month=6, day=1)

    ban_from_site(None, s.user.id, s.mod.id, expiry, 'spam', False)

    block = _sent_activity(route)
    assert block['endTime'].startswith('2030-06-01')


def test_remove_data_is_carried_on_the_wire(db_session, http_mock):
    s = _seed(with_keys=True)
    route, _inst = _site_instance(http_mock)

    ban_from_site(None, s.user.id, s.mod.id, None, 'spam', True)

    assert _sent_activity(route)['removeData'] is True


def test_remove_data_false_is_carried_too(db_session, http_mock):
    """A missing key would not do, so this checks for False itself."""
    s = _seed(with_keys=True)
    route, _inst = _site_instance(http_mock)

    ban_from_site(None, s.user.id, s.mod.id, None, 'spam', False)

    assert _sent_activity(route)['removeData'] is False


def test_a_community_undo_carries_the_communitys_audience(
        db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    unban_from_community(None, s.user.id, s.mod.id, s.community.id, None, 'ok')

    undo = _sent_activity(route)['object']
    assert undo['audience'] == s.community.public_url()


def test_a_site_undo_carries_no_audience(db_session, http_mock):
    """The control for the test above."""
    s = _seed(with_keys=True)
    route, _inst = _site_instance(http_mock)

    unban_from_site(None, s.user.id, s.mod.id, None, 'appealed')

    assert 'audience' not in _sent_activity(route)


def test_a_community_follower_without_an_inbox_is_skipped(
        db_session, http_mock):
    """The second follower shows that the loop goes on after skipping one. An attempt with no inbox would store a second
    log row. The banned user is on the good instance so that no separate delivery is made to their own.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    dud = make_instance('inboxless.example', software='lemmy')
    dud.inbox = None
    dud_member = make_user(dud, 'member_inboxless')
    make_community_member(dud_member, s.community)
    db.session.commit()
    route, good = _follower(s, http_mock, inbox=OTHER_INBOX,
                            domain='good.example')
    s.user.instance_id = good.id
    db.session.commit()

    ban_from_community(None, s.user.id, s.mod.id, s.community.id, None, 'spam')

    assert _delivered_inboxes(route) == {OTHER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_ban_from_site_rolls_back_and_reraises_on_error(
        db_session, http_mock, monkeypatch):
    """A user who doesn't exist makes the task fail before it sends anything. The error must reach Celery, and the
    session must be rolled back before it is closed.
    """
    s = _seed(with_keys=True)
    record = _recording_task_session(monkeypatch)

    with pytest.raises(AttributeError):
        ban_from_site(None, 9999999, s.mod.id, None, 'spam', False)

    assert record.calls == ['rollback', 'close']


def test_unban_from_site_rolls_back_and_reraises_on_error(
        db_session, http_mock, monkeypatch):
    s = _seed(with_keys=True)
    record = _recording_task_session(monkeypatch)

    with pytest.raises(AttributeError):
        unban_from_site(None, 9999999, s.mod.id, None, 'appealed')

    assert record.calls == ['rollback', 'close']


def test_ban_from_community_rolls_back_and_reraises_on_error(
        db_session, http_mock, monkeypatch):
    s = _seed(with_keys=True)
    record = _recording_task_session(monkeypatch)

    with pytest.raises(AttributeError):
        ban_from_community(None, 9999999, s.mod.id, s.community.id, None,
                           'spam')

    assert record.calls == ['rollback', 'close']


def test_unban_from_community_rolls_back_and_reraises_on_error(
        db_session, http_mock, monkeypatch):
    s = _seed(with_keys=True)
    record = _recording_task_session(monkeypatch)

    with pytest.raises(AttributeError):
        unban_from_community(None, 9999999, s.mod.id, s.community.id, None,
                             'ok')

    assert record.calls == ['rollback', 'close']
