"""Telling other servers that a post, reply, community or private message was deleted or restored (an AP Delete, or an
Undo of one), and the batch that deletes posts with a blocked image.

A local community announces the Delete to its followers' instances and signs it, but microblog servers such as Mastodon
get the author's own. A remote community is sent the user's own. A post's Delete also goes to its author's followers,
in the author's name whoever deleted it, and without a moderator's reason. A private message's goes to its recipient.

A delivery that fails is not raised: `post_request` stores an `ActivityPubLog` row for every attempt, even one with no
inbox or to a route that isn't mocked. So a test that something was not sent counts those rows.
"""

import json
import os
import socket
import tempfile
from types import SimpleNamespace

import pytest
import respx

from app import db
from app.constants import NOTIF_REPORT
from app.models import ActivityPubLog, Community, File, Notification, SiteDomain, UserFollower
from app.storefront import clear_domain_cache
from app.shared.tasks.deletes import (
    delete_community, delete_pm, delete_post, delete_posts_with_blocked_images,
    delete_reply, restore_community, restore_pm, restore_post, restore_reply,
)
from tests.factories import (
    make_banned_instance, make_chat_message, make_community,
    make_community_member, make_file, make_follow, make_instance,
    make_instance_block, make_notification, make_post, make_post_reply,
    make_user,
)

PEER_INBOX = 'https://peer.example/inbox'
OTHER_INBOX = 'https://other.example/inbox'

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


def _seed(local_community=True, with_keys=False):
    """A community with a post, and the user who wrote it and deletes it.

    The user signs what goes to a remote community or to their followers, and a local community signs its Announce, so
    `with_keys=True` gives both a key.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'author', local=True, with_keys=with_keys)
    community = make_community('c1')
    if with_keys:
        community.private_key = user.private_key
        community.public_key = user.public_key
    if not local_community:
        community.ap_id = 'c1@peer.example'
        community.ap_profile_id = 'https://peer.example/c/c1'
        community.ap_public_url = 'https://peer.example/c/c1'
        community.ap_inbox_url = PEER_INBOX
        community.ap_domain = 'peer.example'
    db.session.commit()
    post = make_post(community, user, 'https://test.piefed.local/post/1')
    db.session.commit()
    return SimpleNamespace(instance=instance, user=user, community=community,
                           post=post)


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
    """The key a request says it was signed with, which is the only sign of whether the user or the community signed it:
    they share a key here and no signature is verified.
    """
    return route.calls[index].request.headers['signature'].split('"')[1]


def _follower(s, http_mock, inbox=PEER_INBOX, domain='follower.example'):
    """A remote instance with a member of the community, so that the community announces to it. Returns its route and
    the instance.

    It is not one of the author's own followers; `_personal_follower` makes those.
    """
    inst = make_instance(domain, software='lemmy')
    inst.inbox = inbox
    member_user = make_user(inst, f'member_{domain.split(".")[0]}')
    make_community_member(member_user, s.community)
    db.session.commit()
    return http_mock.post(inbox).respond(200, json={}), inst


def test_a_following_instance_without_an_inbox_is_skipped(db_session, http_mock):
    """An attempt with no inbox would make no request, but would store a second log row. The second follower shows that
    the loop goes on after skipping one.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    dud = make_instance('inboxless.example', software='lemmy')
    dud.inbox = None
    make_community_member(make_user(dud, 'member_inboxless'), s.community)
    db.session.commit()
    route, _good = _follower(s, http_mock, inbox=OTHER_INBOX,
                             domain='good.example')

    delete_post(None, s.user.id, s.post.id)

    assert _delivered_inboxes(route) == {OTHER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_a_dormant_following_instance_is_skipped(db_session, http_mock, monkeypatch):
    """`following_instances()` leaves dormant ones out itself, so here it is made to include them: an instance can go
    dormant while the loop runs, and only the loop's own `online()` check stops that send.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    dormant = make_instance('dormant.example', software='lemmy')
    dormant.inbox = OTHER_INBOX
    dormant.dormant = True
    make_community_member(make_user(dormant, 'member_dormant'), s.community)
    db.session.commit()
    route, _good = _follower(s, http_mock)
    real_following_instances = Community.following_instances
    listed = []

    def following_instances(community):
        listed.extend(real_following_instances(community, include_dormant=True))
        return listed

    monkeypatch.setattr(Community, 'following_instances', following_instances)

    delete_post(None, s.user.id, s.post.id)

    assert 'dormant.example' in [instance.domain for instance in listed]
    assert _delivered_inboxes(route) == {PEER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_an_instance_the_user_blocked_is_skipped(db_session, http_mock):
    """The block is the deleting user's own, not the community's."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    blocked = make_instance('blocked.example', software='lemmy')
    blocked.inbox = OTHER_INBOX
    make_community_member(make_user(blocked, 'member_blocked'), s.community)
    make_instance_block(s.user, blocked)
    db.session.commit()
    route, _good = _follower(s, http_mock)

    delete_post(None, s.user.id, s.post.id)

    assert _delivered_inboxes(route) == {PEER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_a_site_banned_instance_is_skipped(db_session, http_mock):
    """A ban by the whole site, which is stored apart from a user's own block."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    banned = make_instance('banned.example', software='lemmy')
    banned.inbox = OTHER_INBOX
    make_community_member(make_user(banned, 'member_banned'), s.community)
    make_banned_instance('banned.example')
    db.session.commit()
    route, _good = _follower(s, http_mock)

    delete_post(None, s.user.id, s.post.id)

    assert _delivered_inboxes(route) == {PEER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_delete_post_announces_to_the_communitys_followers(db_session, http_mock):
    """The Delete inside the Announce has no context of its own."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    delete_post(None, s.user.id, s.post.id)

    announce = _sent_activity(route)
    assert announce['type'] == 'Announce'
    assert announce['object']['type'] == 'Delete'
    # Pixelfed acts only on an embedded Tombstone; Mastodon and Lemmy take both forms.
    assert announce['object']['object'] == {'id': s.post.public_url(), 'type': 'Tombstone'}
    assert '@context' not in announce['object']


def test_a_remote_community_delete_is_sent_direct(db_session, http_mock):
    """Sent as it is, with no Announce around it."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    delete_post(None, s.user.id, s.post.id)

    delete = _sent_activity(route)
    assert delete['type'] == 'Delete'
    assert delete['actor'] == s.user.public_url()
    assert delete['audience'] == s.community.public_url()


def test_the_announce_is_signed_by_the_community(db_session, http_mock):
    """The Announce is the community's activity, though the Delete inside it is the user's."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    delete_post(None, s.user.id, s.post.id)

    assert _key_id_of(route) == s.community.public_url() + '#main-key'


def test_the_remote_delete_is_signed_by_the_user(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    delete_post(None, s.user.id, s.post.id)

    assert _key_id_of(route) == s.user.public_url() + '#main-key'


def test_a_moderator_delete_still_clears_notifications(db_session, http_mock):
    """A removal by a moderator is one with a reason."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    make_notification(s.user, s.post)

    delete_post(None, s.user.id, s.post.id, reason='spam')

    assert db.session.query(Notification).count() == 0
    assert len(route.calls) == 1


def test_an_author_delete_clears_notifications_too(db_session, http_mock):
    """The control for the test above."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    make_notification(s.user, s.post)

    delete_post(None, s.user.id, s.post.id)

    assert db.session.query(Notification).count() == 0
    assert len(route.calls) == 1


@pytest.mark.parametrize('column', ['private', 'local_only'])
def test_a_delete_that_goes_nowhere_clears_notifications_too(db_session, http_mock, column):
    s = _seed(with_keys=True)
    setattr(s.community, column, True)
    make_notification(s.user, s.post)
    make_notification(s.user, s.post, notif_type=NOTIF_REPORT)

    delete_post(None, s.user.id, s.post.id)

    assert db.session.query(ActivityPubLog).count() == 0
    assert db.session.query(Notification).one().notif_type == NOTIF_REPORT


def test_a_remote_users_delete_clears_notifications_too(db_session, http_mock):
    """Nothing is sent in a remote account's name."""
    s = _seed(with_keys=True)
    make_notification(s.user, s.post)
    remote = make_user(make_instance('peer.example'), 'faraway')

    delete_post(None, remote.id, s.post.id)

    assert db.session.query(Notification).count() == 0


def test_a_restore_leaves_notifications_alone(db_session, http_mock):
    s = _seed(with_keys=True)
    s.community.private = True
    make_notification(s.user, s.post)

    restore_post(None, s.user.id, s.post.id)

    assert db.session.query(Notification).count() == 1


def test_a_report_notification_survives_the_delete(db_session, http_mock):
    """Moderators still need the report after the post is gone."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    make_notification(s.user, s.post)
    make_notification(s.user, s.post, notif_type=NOTIF_REPORT)

    delete_post(None, s.user.id, s.post.id)

    assert db.session.query(Notification).count() == 1
    assert db.session.query(Notification).one().notif_type == NOTIF_REPORT
    assert len(route.calls) == 1


def _following_instance_without_a_mocked_route(s, inbox=PEER_INBOX, domain='follower.example'):
    """Like `_follower`, but with no route, for tests that expect no delivery: `http_mock` fails a route that is never
    called. An attempt to send there would store a log row.
    """
    inst = make_instance(domain, software='lemmy')
    inst.inbox = inbox
    member_user = make_user(inst, f'member_{domain.split(".")[0]}')
    make_community_member(member_user, s.community)
    db.session.commit()
    return inst


def test_a_local_only_community_sends_no_reply_delete(db_session, http_mock):
    """The community has a follower and so has the author, so there is somewhere to send it. Two checks stop it, the
    early return for a reply and the one on the community's own branch: either is enough.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    _following_instance_without_a_mocked_route(s)
    _personal_follower_without_a_mocked_route(s)
    reply = make_post_reply(s.post, s.user)
    s.community.local_only = True
    db.session.commit()

    delete_reply(None, s.user.id, reply.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_local_only_community_sends_no_post_delete_without_followers(
        db_session, http_mock):
    """The community has a follower, so there is somewhere to send it. Two checks stop it, the early return for a post
    whose author has no followers and the one on the community's own branch: either is enough.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    _following_instance_without_a_mocked_route(s)
    s.community.local_only = True
    db.session.commit()

    delete_post(None, s.user.id, s.post.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_private_community_sends_no_delete(db_session, http_mock):
    """`local_only` stays False, or it would be what stops the delivery. The community has a follower, so there is
    somewhere to send it.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    _following_instance_without_a_mocked_route(s)
    s.community.private = True
    db.session.commit()

    delete_post(None, s.user.id, s.post.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_the_blocked_image_batch_deletes_every_post(db_session, http_mock):
    """Two posts, because a failure after the first is deleted would look the same as success with only one."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    second = make_post(s.community, s.user, 'https://test.piefed.local/post/2')
    db.session.commit()

    delete_posts_with_blocked_images([s.post.id, second.id], s.user.id, False)

    # The task wrote through a session of its own, so this one still holds the old values.
    db.session.expire_all()

    assert s.post.deleted is True
    assert second.deleted is True
    assert _delivered_inboxes(route) == {PEER_INBOX}
    assert len(route.calls) == 2


def test_the_blocked_image_batch_skips_a_missing_post(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    delete_posts_with_blocked_images([999999, s.post.id], s.user.id, False)

    # The task wrote through a session of its own, so this one still holds the old values.
    db.session.expire_all()

    assert s.post.deleted is True
    assert len(route.calls) == 1


def test_the_blocked_image_batch_recalculates_cross_posts_and_removes_the_file(
        db_session, http_mock):
    """The two posts name each other, so that both sides of the clean-up show. The image is a real file, since deleting
    one that isn't there does nothing.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    other = make_post(s.community, s.user, 'https://test.piefed.local/post/cross')
    db.session.commit()
    other.cross_posts = [s.post.id]
    s.post.cross_posts = [other.id]
    os.makedirs('app/static/media', exist_ok=True)   # only the media folders are ever unlinked from
    fd, real_file_path = tempfile.mkstemp(prefix='probe_longname_', suffix='.png', dir='app/static/media')
    os.close(fd)
    try:
        assert os.path.isfile(real_file_path)
        image = make_file(file_path=real_file_path)
        s.post.url = 'https://test.piefed.local/image.png'
        s.post.image_id = image.id
        db.session.commit()

        delete_posts_with_blocked_images([s.post.id], s.user.id, False)

        # The task wrote through a session of its own, so this one still holds the old values.
        db.session.expire_all()

        assert s.post.deleted is True
        assert len(route.calls) == 1
        assert s.post.cross_posts == []
        assert other.cross_posts == []
        assert not os.path.isfile(real_file_path)
    finally:
        if os.path.isfile(real_file_path):
            os.remove(real_file_path)


def test_the_blocked_image_batch_rolls_back_when_the_image_delete_fails(
        db_session, monkeypatch):
    """A failure of the disk is simulated, because an image id that doesn't exist would be refused by the foreign key.
    """
    def _boom(self, *args, **kwargs):
        raise RuntimeError('disk unavailable')
    monkeypatch.setattr(File, 'delete_from_disk', _boom)
    record = _recording_task_session(monkeypatch)
    s = _seed(with_keys=True)
    _make_deliverable(s)
    image = make_file()
    s.post.image_id = image.id
    db.session.commit()

    with pytest.raises(RuntimeError):
        delete_posts_with_blocked_images([s.post.id], s.user.id, False)

    assert record.calls == ['rollback', 'close']


def test_an_offline_community_instance_sends_no_delete(db_session, http_mock):
    """It is the community's own instance that is offline; its follower's is not."""
    s = _seed(with_keys=True)
    _make_deliverable(s, online=False)
    _following_instance_without_a_mocked_route(s)

    delete_post(None, s.user.id, s.post.id)

    assert db.session.query(ActivityPubLog).count() == 0


def _recording_task_session(monkeypatch):
    """Record the calls to `rollback` and `close`, in order, on the real session that the task uses.

    It replaces the name in the `deletes` module, which imported `get_task_session` directly.
    """
    from app import db as _db
    from sqlalchemy.orm import Session as _Session
    import app.shared.tasks.deletes as deletes_module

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

    monkeypatch.setattr(deletes_module, 'get_task_session', _make)
    return record


@pytest.mark.parametrize('task, kwarg', [
    (delete_reply, 'reply_id'),
    (restore_reply, 'reply_id'),
    (delete_post, 'post_id'),
    (restore_post, 'post_id'),
    (delete_community, 'community_id'),
    (restore_community, 'community_id'),
])
def test_each_wrapper_rolls_back_and_reraises(db_session, monkeypatch, task, kwarg):
    """The error must reach Celery, and the session must be rolled back before it is closed."""
    record = _recording_task_session(monkeypatch)
    # The failure is made here because a missing post is not an error: `delete_object` returns quietly for one.
    monkeypatch.setattr('app.shared.tasks.deletes.delete_object', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom')))

    with pytest.raises(Exception):
        task(None, 1, **{kwarg: 999999})

    assert record.calls == ['rollback', 'close']


def test_restore_post_sends_an_undo(db_session, http_mock):
    """Neither the Undo nor the Delete inside it has a context of its own; only the Announce does."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    restore_post(None, s.user.id, s.post.id)

    announce = _sent_activity(route)
    assert announce['object']['type'] == 'Undo'
    assert '@context' not in announce['object']
    assert announce['object']['object']['type'] == 'Delete'
    assert '@context' not in announce['object']['object']


def test_a_remote_restore_nests_a_context_free_delete(db_session, http_mock):
    """Only the Delete's missing context is checked: sending adds one to the outer activity if it has none."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    route = http_mock.post(PEER_INBOX).respond(200, json={})

    restore_post(None, s.user.id, s.post.id)

    undo = _sent_activity(route)
    assert undo['type'] == 'Undo'
    assert undo['object']['type'] == 'Delete'
    assert '@context' not in undo['object']


def test_delete_community_addresses_the_community_itself(db_session, http_mock):
    """A community is named by its address, unlike a post or a reply, which is sent as a Tombstone."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    delete_community(None, s.user.id, s.community.id)

    announce = _sent_activity(route)
    assert announce['object']['object'] == s.community.public_url()


def test_restore_community_sends_an_undo_of_a_community_delete(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)

    restore_community(None, s.user.id, s.community.id)

    announce = _sent_activity(route)
    assert announce['object']['type'] == 'Undo'
    assert announce['object']['object']['object'] == s.community.public_url()


def test_restore_reply_sends_an_undo_of_a_reply_delete(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    reply = make_post_reply(s.post, s.user)
    db.session.commit()

    restore_reply(None, s.user.id, reply.id)

    announce = _sent_activity(route)
    assert announce['object']['type'] == 'Undo'
    assert announce['object']['object']['object'] == {'id': reply.public_url(), 'type': 'Tombstone'}


def test_delete_reply_names_the_reply_as_a_tombstone(db_session, http_mock):
    """Pixelfed ignores a Delete whose object is only an address."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    route, _inst = _follower(s, http_mock)
    reply = make_post_reply(s.post, s.user)
    db.session.commit()

    delete_reply(None, s.user.id, reply.id)

    assert _sent_activity(route)['object']['object'] == {'id': reply.public_url(), 'type': 'Tombstone'}


def _personal_follower(s, http_mock, inbox=OTHER_INBOX, domain='fan.example'):
    """A remote instance with a follower of the author, which is not a member of the community. Returns its route, the
    instance and the follower.

    `is_inward=True` means that they follow the author, and not the other way round.
    """
    inst = make_instance(domain, software='lemmy')
    inst.inbox = inbox
    fan = make_user(inst, f'fan_{domain.split(".")[0]}')
    make_follow(s.user, fan, is_inward=True)
    db.session.commit()
    return http_mock.post(inbox).respond(200, json={}), inst, fan


def _personal_follower_without_a_mocked_route(s, inbox=OTHER_INBOX, domain='fan.example'):
    """Like `_personal_follower`, but with no route, for tests that expect no delivery. Returns the instance and the
    follower.
    """
    inst = make_instance(domain, software='lemmy')
    inst.inbox = inbox
    fan = make_user(inst, f'fan_{domain.split(".")[0]}')
    make_follow(s.user, fan, is_inward=True)
    db.session.commit()
    return inst, fan


def test_a_post_delete_reaches_the_authors_own_followers(db_session, http_mock):
    """The community is remote, so that there is no Announce to confuse this with. The log rows are counted because the
    set of inboxes would not show a second delivery to the same one.
    """
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    community_route = http_mock.post(PEER_INBOX).respond(200, json={})
    fan_route, _inst, fan = _personal_follower(s, http_mock)

    delete_post(None, s.user.id, s.post.id)

    assert _delivered_inboxes(fan_route) == {OTHER_INBOX}
    assert fan.public_url() in _sent_activity(fan_route)['cc']
    assert len(community_route.calls) == 1
    assert db.session.query(ActivityPubLog).count() == 2


@pytest.mark.parametrize('inbox, dormant', [(OTHER_INBOX, True), (None, False)])
def test_a_dormant_or_inboxless_follower_instance_is_not_sent_the_delete(
        db_session, http_mock, inbox, dormant):
    """The one log row is the delivery to the community."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    community_route = http_mock.post(PEER_INBOX).respond(200, json={})
    inst, _fan = _personal_follower_without_a_mocked_route(s, inbox=inbox)
    inst.dormant = dormant
    db.session.commit()

    delete_post(None, s.user.id, s.post.id)

    assert len(community_route.calls) == 1
    assert db.session.query(ActivityPubLog).count() == 1


def test_a_follower_row_with_no_resolvable_account_is_skipped_in_the_cc_list(
        db_session, http_mock):
    """A follower row may have no account. The other follower shows that the loop goes on after skipping one."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    community_route = http_mock.post(PEER_INBOX).respond(200, json={})
    fan_route, _inst, fan = _personal_follower(s, http_mock)
    ghost = UserFollower(local_user_id=s.user.id, remote_user_id=None,
                          is_accepted=True, is_inward=True)
    db.session.add(ghost)
    db.session.commit()

    delete_post(None, s.user.id, s.post.id)

    assert fan.public_url() in _sent_activity(fan_route)['cc']
    assert len(community_route.calls) == 1


def test_every_resolvable_follower_is_named_in_the_cc_list(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    community_route = http_mock.post(PEER_INBOX).respond(200, json={})
    first_route, _first_inst, first_fan = _personal_follower(
        s, http_mock, inbox=OTHER_INBOX, domain='fan.example')
    second_route, _second_inst, second_fan = _personal_follower(
        s, http_mock, inbox='https://second.example/inbox', domain='second.example')

    delete_post(None, s.user.id, s.post.id)

    cc = _sent_activity(first_route)['cc']
    assert first_fan.public_url() in cc
    assert second_fan.public_url() in cc
    assert len(community_route.calls) == 1
    assert len(second_route.calls) == 1


def test_a_reply_delete_does_not_reach_the_authors_followers(db_session, http_mock):
    """Only a post is sent to the author's followers. The one log row is the delivery to the community."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    community_route = http_mock.post(PEER_INBOX).respond(200, json={})
    _inst, _fan = _personal_follower_without_a_mocked_route(s)
    reply = make_post_reply(s.post, s.user)
    db.session.commit()

    delete_reply(None, s.user.id, reply.id)

    assert len(community_route.calls) == 1
    assert db.session.query(ActivityPubLog).count() == 1


@pytest.mark.parametrize('task, inner', [(delete_post, False), (restore_post, True)])
@pytest.mark.parametrize('by_author', [False, True])
def test_only_the_community_is_told_the_reason_of_a_removal(db_session, http_mock, task, inner, by_author):
    """The author's followers' servers are asked to delete the post, or to take it back, but the reason is between the
    moderators and the author. The batch for blocked images gives one even when the post is the admin's own.
    """
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    community_route = http_mock.post(PEER_INBOX).respond(200, json={})
    fan_route, _inst, _fan = _personal_follower(s, http_mock)
    remover = s.user if by_author else _moderator_with_a_follower(s)

    task(None, remover.id, s.post.id, reason='spam')

    told = [_sent_activity(route) for route in (community_route, fan_route)]
    deletes = [sent['object'] if inner else sent for sent in told]
    assert [sent['type'] for sent in deletes] == ['Delete', 'Delete']
    assert [sent.get('summary') for sent in deletes] == ['spam', None]
    assert deletes[1]['actor'] == told[1]['actor'] == s.user.public_url()
    assert 'spam' not in json.dumps(told[1])
    assert db.session.query(ActivityPubLog).count() == 2


def test_a_follower_on_an_already_notified_domain_is_not_sent_to_twice(
        db_session, http_mock):
    """The follower is on the community's own instance, which has already been told. The one log row shows that it was
    told only once.
    """
    s = _seed(local_community=False, with_keys=True)
    peer = _make_deliverable(s)
    s.community.ap_domain = peer.domain
    db.session.commit()
    http_mock.post(PEER_INBOX).respond(200, json={})
    fan = make_user(peer, 'fan_same_domain')
    peer.inbox = PEER_INBOX
    make_follow(s.user, fan, is_inward=True)
    db.session.commit()

    delete_post(None, s.user.id, s.post.id)

    assert db.session.query(ActivityPubLog).count() == 1


def test_a_local_only_community_still_reaches_the_authors_followers(
        db_session, http_mock):
    """The community's own inbox has no route, and an attempt to send there would store a second log row."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    fan_route, _inst, _fan = _personal_follower(s, http_mock)
    s.community.local_only = True
    db.session.commit()

    delete_post(None, s.user.id, s.post.id)

    assert _delivered_inboxes(fan_route) == {OTHER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_a_local_only_local_community_announces_nothing_to_its_followers(
        db_session, http_mock):
    """The community's follower has no route, and an attempt to send there would store a second log row."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    _following_instance_without_a_mocked_route(s)
    fan_route, _inst, _fan = _personal_follower(s, http_mock)
    s.community.local_only = True
    db.session.commit()

    delete_post(None, s.user.id, s.post.id)

    assert _delivered_inboxes(fan_route) == {OTHER_INBOX}
    assert db.session.query(ActivityPubLog).count() == 1


def test_delete_pm_sends_a_delete_to_the_remote_recipient(db_session, http_mock):
    s = _seed(with_keys=True)
    peer = make_instance('pm.example', software='lemmy')
    recipient = make_user(peer, 'recipient')
    recipient.ap_inbox_url = OTHER_INBOX
    db.session.commit()
    message = make_chat_message(s.user, recipient, 'https://test.piefed.local/pm/1')
    db.session.commit()
    route = http_mock.post(OTHER_INBOX).respond(200, json={})

    delete_pm(None, message.id)

    delete = _sent_activity(route)
    assert delete['type'] == 'Delete'
    assert delete['object'] == {'id': message.ap_id, 'type': 'Tombstone'}  # Pixelfed finds a message by its Tombstone
    assert _key_id_of(route) == s.user.public_url() + '#main-key'


def test_restore_pm_wraps_the_delete_in_an_undo(db_session, http_mock):
    s = _seed(with_keys=True)
    peer = make_instance('pm.example', software='lemmy')
    recipient = make_user(peer, 'recipient')
    recipient.ap_inbox_url = OTHER_INBOX
    db.session.commit()
    message = make_chat_message(s.user, recipient, 'https://test.piefed.local/pm/1')
    db.session.commit()
    route = http_mock.post(OTHER_INBOX).respond(200, json={})

    restore_pm(None, message.id)

    undo = _sent_activity(route)
    assert undo['type'] == 'Undo'
    assert undo['object']['type'] == 'Delete'
    assert '@context' not in undo['object']


def test_delete_pm_rolls_back_and_reraises_on_a_missing_message(db_session, monkeypatch):
    record = _recording_task_session(monkeypatch)

    with pytest.raises(Exception):
        delete_pm(None, 999999)

    assert record.calls == ['rollback', 'close']


def test_restore_pm_rolls_back_and_reraises_on_a_missing_message(db_session, monkeypatch):
    record = _recording_task_session(monkeypatch)

    with pytest.raises(Exception):
        restore_pm(None, 999999)

    assert record.calls == ['rollback', 'close']


def test_a_pm_to_a_local_recipient_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)
    recipient = make_user(s.instance, 'local_recipient', local=True)
    db.session.commit()
    message = make_chat_message(s.user, recipient, 'https://test.piefed.local/pm/1')
    db.session.commit()

    delete_pm(None, message.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_the_blocked_image_batch_removes_every_album_image_from_disk(db_session, http_mock):
    """Any image of the album may be the blocked one. The third file only records a blocked image that was never part of
    the album, so it stays.
    """
    from app.models import GALLERY_BLOCKED_WEIGHT, post_file
    s = _seed(with_keys=True)
    _make_deliverable(s)
    _follower(s, http_mock)
    paths = []
    try:
        files = []
        for weight in (0, 1, GALLERY_BLOCKED_WEIGHT):
            os.makedirs('app/static/media', exist_ok=True)   # only the media folders are ever unlinked from
            fd, path = tempfile.mkstemp(prefix='probe_longname_', suffix='.png', dir='app/static/media')
            os.close(fd)
            paths.append(path)
            files.append((make_file(file_path=path), weight))
        db.session.commit()
        for file, weight in files:
            db.session.execute(post_file.insert().values(
                post_id=s.post.id, file_id=file.id, weight=weight))
        db.session.commit()
        assert all(os.path.isfile(path) for path in paths)

        delete_posts_with_blocked_images([s.post.id], s.user.id, False)

        db.session.expire_all()
        assert s.post.deleted is True
        assert not os.path.isfile(paths[0])
        assert not os.path.isfile(paths[1])
        assert os.path.isfile(paths[2])
    finally:
        for path in paths:
            if os.path.isfile(path):
                os.remove(path)


@pytest.fixture
def lenient_http():
    """Like `http_mock`, but a route may go unused, for a test with routes that must not be called."""
    with respx.mock(assert_all_called=False) as router:
        yield router


def test_a_delete_reaches_the_authors_remote_followers_and_never_who_the_author_follows(db_session, lenient_http):
    """Neither the instance of someone the author follows nor a follower on another domain of this server is sent the
    Delete.
    """
    s = _seed(with_keys=True)
    _make_deliverable(s)
    community_follower = _follower(s, lenient_http, inbox='https://community-fan.example/inbox',
                                   domain='community-fan.example')[0]
    db.session.add(SiteDomain(domain='shop.example'))
    db.session.commit()
    clear_domain_cache()
    followed_home = make_instance('followed.example', software='lemmy')
    followed_home.inbox = 'https://followed.example/inbox'
    follower_home = make_instance('fan.example', software='lemmy')
    follower_home.inbox = 'https://fan.example/inbox'
    sister = make_instance('shop.example', software='piefed')
    sister.inbox = 'https://shop.example/inbox'
    followed = make_user(followed_home, 'followed')
    follower = make_user(follower_home, 'fan')
    make_follow(s.user, followed, is_inward=False)
    make_follow(s.user, follower, is_inward=True)
    make_follow(s.user, make_user(sister, 'sisterfan'), is_inward=True)
    db.session.commit()
    fan = lenient_http.post('https://fan.example/inbox').respond(200, json={})
    lenient_http.post('https://followed.example/inbox').respond(200, json={})
    delete_post(None, s.user.id, s.post.id)
    clear_domain_cache()

    assert len(fan.calls) == 1 and _sent_activity(fan)['type'] == 'Delete'
    cc = _sent_activity(fan)['cc']   # names the author's followers, never the accounts the author follows
    assert follower.public_url() in cc and followed.public_url() not in cc
    assert _sent_activity(community_follower)['type'] == 'Announce'   # the community's followers still get it
    assert {str(call.request.url) for call in lenient_http.calls} == {
        'https://fan.example/inbox', 'https://community-fan.example/inbox'}


def _moderator_with_a_follower(s):
    """A local moderator of the community, whose own follower is on an instance with no mocked route."""
    moderator = make_user(s.instance, 'moderator', local=True, with_keys=True)
    make_community_member(moderator, s.community, is_moderator=True)
    home = make_instance('modfan.example', software='lemmy')
    home.inbox = 'https://modfan.example/inbox'
    make_follow(moderator, make_user(home, 'modfan'), is_inward=True)
    db.session.commit()
    return moderator


@pytest.mark.parametrize('local_community', [True, False])
def test_a_moderators_removal_reaches_the_authors_followers_in_the_authors_name(db_session, http_mock, local_community):
    """The moderator's followers never had the post, and a server deletes a post only at its author's word. The log
    rows would show a delivery to the moderator's follower.
    """
    s = _seed(local_community=local_community, with_keys=True)
    _make_deliverable(s)
    if not local_community:
        http_mock.post(PEER_INBOX).respond(200, json={})
    fan_route, _inst, fan = _personal_follower(s, http_mock)
    moderator = _moderator_with_a_follower(s)

    delete_post(None, moderator.id, s.post.id)

    sent = _sent_activity(fan_route)
    assert (sent['type'], sent['actor']) == ('Delete', s.user.public_url())
    assert sent['object']['id'] == s.post.public_url()
    assert fan.public_url() in sent['cc']
    assert _key_id_of(fan_route) == s.user.public_url() + '#main-key'
    assert db.session.query(ActivityPubLog).count() == (1 if local_community else 2)


def test_a_moderators_restore_reaches_the_authors_followers_in_the_authors_name(db_session, http_mock):
    """Both the Undo and the Delete inside it are the author's, or a server would refuse the pair."""
    s = _seed(with_keys=True)
    _make_deliverable(s)
    fan_route, _inst, _fan = _personal_follower(s, http_mock)
    moderator = _moderator_with_a_follower(s)

    restore_post(None, moderator.id, s.post.id)

    sent = _sent_activity(fan_route)
    assert (sent['type'], sent['object']['type']) == ('Undo', 'Delete')
    assert sent['actor'] == sent['object']['actor'] == s.user.public_url()
    assert _key_id_of(fan_route) == s.user.public_url() + '#main-key'
    assert db.session.query(ActivityPubLog).count() == 1


@pytest.mark.parametrize('case', ['remote', 'deleted'])
def test_a_removal_is_not_sent_for_an_author_who_cannot_sign_it(db_session, http_mock, case):
    """A remote author's Delete is their own server's to send, and a deleted account sends nothing. The community is
    still told, which is the one log row.
    """
    s = _seed(local_community=False, with_keys=True)
    peer = _make_deliverable(s)
    community_route = http_mock.post(PEER_INBOX).respond(200, json={})
    _personal_follower_without_a_mocked_route(s)
    moderator = _moderator_with_a_follower(s)
    if case == 'remote':
        s.post.user_id = make_user(peer, 'remoteauthor').id
    else:
        s.user.deleted = True
    db.session.commit()

    delete_post(None, moderator.id, s.post.id)

    assert len(community_route.calls) == 1
    assert db.session.query(ActivityPubLog).count() == 1


def test_a_moderators_removal_in_a_local_only_community_reaches_the_authors_followers(db_session, http_mock):
    s = _seed(with_keys=True)
    _make_deliverable(s)
    fan_route, _inst, _fan = _personal_follower(s, http_mock)
    moderator = make_user(s.instance, 'moderator', local=True, with_keys=True)   # nobody follows this one
    s.community.local_only = True
    db.session.commit()

    delete_post(None, moderator.id, s.post.id)

    assert _sent_activity(fan_route)['actor'] == s.user.public_url()
    assert db.session.query(ActivityPubLog).count() == 1
