"""The follow and unfollow tasks, which send ActivityPub Follow and Undo.

Each task sends at most one request, to the inbox of the community, feed or user itself, never to `Instance.inbox`. Most
also write or delete a join or follow request row, so the tests check the row as well as the request.

`post_request` writes an `ActivityPubLog` row for every delivery it attempts and swallows the error respx raises for an
unregistered route, so a count of 0 rows is what shows that nothing was sent.

`join_community` reports back by `src`: SRC_WEB flashes, SRC_PLD returns a dict and SRC_API raises a refusal. The tasks
are called directly, not queued, so the return value can be checked. A flash needs a request context, and inside one
`patch_db_session` does nothing, so the SRC_WEB tests check rows with fresh queries.
"""

import json
import socket
from types import SimpleNamespace

import pytest
from flask import current_app, get_flashed_messages

from app import db
from app.constants import SRC_API, SRC_PLD, SRC_PLG, SRC_WEB
from app.models import ActivityPubLog, CommunityJoinRequest, FeedJoinRequest, InstanceBan, UserFollowRequest
from app.shared.tasks.follows import (
    follow_user, join_community, leave_community, leave_feed, unfollow_user,
)
from tests.factories import (
    make_banned_instance, make_community, make_community_ban,
    make_community_join_request, make_feed, make_feed_join_request,
    make_instance, make_instance_block, make_local_feed, make_user,
    make_user_follow_request,
)

PEER_INBOX = 'https://peer.example/inbox'

_REAL_GETADDRINFO = socket.getaddrinfo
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


def _seed(local_community=True, with_keys=False):
    """An instance, a community and the `user` who joins or leaves it, committed. A test that reaches a send needs
    `with_keys=True`, because the user signs it.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'joiner', local=True, with_keys=with_keys)
    community = make_community('c1')
    if not local_community:
        community.ap_id = 'c1@peer.example'
        community.ap_profile_id = 'https://peer.example/c/c1'
        community.ap_public_url = 'https://peer.example/c/c1'
        community.ap_inbox_url = PEER_INBOX
        community.ap_domain = 'peer.example'
    db.session.commit()
    return SimpleNamespace(instance=instance, user=user, community=community)


def _make_online(s, online=True):
    """Move the community onto a new peer Instance, online or not, and return that instance. Its domain, `peer.example`,
    is what the ban and block tests match.
    """
    peer = make_instance('peer.example', software='lemmy')
    if not online:
        peer.dormant = True
        peer.gone_forever = True
    s.community.instance_id = peer.id
    db.session.commit()
    return peer


def _peer_route(http_mock, inbox=PEER_INBOX):
    """A route for a delivery the test expects. `http_mock` fails when a registered route is never called, so don't use
    it when nothing should be sent.
    """
    return http_mock.post(inbox).respond(200, json={})


def _sent_activity(route, index=-1):
    """The JSON body of the request `route` captured, by default the most recent."""
    return json.loads(route.calls[index].request.content)


def test_joining_a_remote_community_sends_a_follow(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_online(s)
    route = _peer_route(http_mock)

    join_community(None, s.user.id, s.community.id, SRC_API)

    assert db.session.query(CommunityJoinRequest).count() == 1
    follow = _sent_activity(route)
    assert follow['type'] == 'Follow'
    assert follow['actor'] == s.user.public_url()
    assert follow['object'] == s.community.public_url()


def test_following_a_remote_user_sends_a_follow(db_session, http_mock):
    s = _seed(with_keys=True)
    peer = make_instance('peer.example', software='lemmy')
    target = make_user(peer, 'target')
    target.ap_inbox_url = PEER_INBOX
    db.session.commit()
    route = _peer_route(http_mock)

    follow_user(target.id, s.user.id, send_async=False)

    assert db.session.query(UserFollowRequest).count() == 1
    follow = _sent_activity(route)
    assert follow['type'] == 'Follow'
    assert follow['object'] == target.public_url()


def test_following_a_local_user_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)
    target = make_user(s.instance, 'localtarget', local=True)
    db.session.commit()

    follow_user(target.id, s.user.id, send_async=False)

    assert db.session.query(UserFollowRequest).count() == 0
    assert db.session.query(ActivityPubLog).count() == 0


def test_follow_user_reraises_rather_than_swallowing(db_session, http_mock):
    """A failure must reach Celery. An unknown user id is the cheapest way to cause one."""
    s = _seed(with_keys=True)

    with pytest.raises(Exception):
        follow_user(999999, s.user.id, send_async=False)


def test_joining_a_local_community_sends_nothing(db_session, http_mock):
    """Joining a local community is instant."""
    s = _seed(with_keys=True)

    result = join_community(None, s.user.id, s.community.id, SRC_API)

    assert db.session.query(CommunityJoinRequest).count() == 0
    assert db.session.query(ActivityPubLog).count() == 0
    assert result is True


def test_joining_an_offline_remote_community_sends_nothing(db_session, http_mock):
    """An offline instance cannot answer a Follow, so the join is instant, as for a local community."""
    s = _seed(local_community=False, with_keys=True)
    _make_online(s, online=False)

    result = join_community(None, s.user.id, s.community.id, SRC_API)

    assert db.session.query(CommunityJoinRequest).count() == 0
    assert db.session.query(ActivityPubLog).count() == 0
    assert result is True


def test_joining_returns_the_preload_status_for_src_pld(db_session, http_mock):
    s = _seed(with_keys=True)

    result = join_community(None, s.user.id, s.community.id, SRC_PLD)

    assert result == {'status': 'joined'}


def test_joining_flashes_and_returns_none_for_src_web(db_session, http_mock):
    s = _seed(with_keys=True)

    with current_app.test_request_context('/'):
        result = join_community(None, s.user.id, s.community.id, SRC_WEB)
        messages = get_flashed_messages()

    assert result is None
    assert db.session.query(ActivityPubLog).count() == 0
    assert len(messages) == 1
    assert s.community.display_name() in messages[0]


def test_a_banned_user_cannot_join_and_raises_for_src_api(db_session, http_mock):
    """The message is matched because every refusal raises a bare `Exception`."""
    s = _seed(with_keys=True)
    make_community_ban(s.user, s.community)

    with pytest.raises(Exception, match='banned_from_community'):
        join_community(None, s.user.id, s.community.id, SRC_API)

    assert db.session.query(CommunityJoinRequest).count() == 0


def test_an_instance_banned_user_cannot_join_and_raises_for_src_api(db_session, http_mock):
    """A ban from the community's whole instance counts as a ban from the community."""
    s = _seed(with_keys=True)
    db.session.add(InstanceBan(user_id=s.user.id, instance_id=s.community.instance_id))
    db.session.commit()

    with pytest.raises(Exception, match='banned_from_community'):
        join_community(None, s.user.id, s.community.id, SRC_API)

    assert db.session.query(CommunityJoinRequest).count() == 0


def test_a_banned_user_gets_the_preload_flag_for_src_pld(db_session, http_mock):
    s = _seed(with_keys=True)
    make_community_ban(s.user, s.community)

    result = join_community(None, s.user.id, s.community.id, SRC_PLD)

    assert result == {'user_banned': True}


def test_a_banned_user_joining_async_returns_without_a_message(db_session, http_mock):
    """The outcome depends on `send_async`: only a synchronous caller is told why."""
    s = _seed(with_keys=True)
    make_community_ban(s.user, s.community)

    result = join_community(True, s.user.id, s.community.id, SRC_PLD)

    assert result is None
    assert db.session.query(CommunityJoinRequest).count() == 0


def test_a_community_on_a_user_blocked_instance_cannot_be_joined(db_session, http_mock):
    """The user's own block of the instance, not a site-wide ban."""
    s = _seed(local_community=False, with_keys=True)
    peer = _make_online(s)
    make_instance_block(s.user, peer)
    db.session.commit()

    result = join_community(None, s.user.id, s.community.id, SRC_PLD)

    assert result == {'community_on_banned_or_blocked_instance': True}
    assert db.session.query(CommunityJoinRequest).count() == 0


def test_a_community_on_a_site_banned_instance_cannot_be_joined(db_session, http_mock):
    """The site-wide ban, which is kept in another table than a user's block."""
    s = _seed(local_community=False, with_keys=True)
    _make_online(s)
    make_banned_instance('peer.example')
    db.session.commit()

    result = join_community(None, s.user.id, s.community.id, SRC_PLD)

    assert result == {'community_on_banned_or_blocked_instance': True}


def test_a_blocked_instance_raises_for_src_api(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    peer = _make_online(s)
    make_instance_block(s.user, peer)
    db.session.commit()

    with pytest.raises(Exception, match='community_on_banned_or_blocked_instance'):
        join_community(None, s.user.id, s.community.id, SRC_API)


def test_a_banned_user_gets_a_flash_for_src_web(db_session, http_mock):
    """The text is checked because the other refusal flashes too."""
    s = _seed(with_keys=True)
    make_community_ban(s.user, s.community)

    with current_app.test_request_context('/'):
        result = join_community(None, s.user.id, s.community.id, SRC_WEB)
        messages = get_flashed_messages()

    assert result is None
    assert db.session.query(CommunityJoinRequest).count() == 0
    assert len(messages) == 1
    assert messages[0] == 'You cannot join this community'


def test_a_blocked_instance_gets_a_flash_for_src_web(db_session, http_mock):
    """The text is checked because the other refusal flashes too."""
    s = _seed(local_community=False, with_keys=True)
    peer = _make_online(s)
    make_instance_block(s.user, peer)
    db.session.commit()

    with current_app.test_request_context('/'):
        result = join_community(None, s.user.id, s.community.id, SRC_WEB)
        messages = get_flashed_messages()

    assert result is None
    assert len(messages) == 1
    assert messages[0] == 'Community is on banned or blocked instance'


def test_a_banned_user_with_an_unrecognized_src_falls_through_to_bare_return(
        db_session, http_mock):
    """SRC_PLG, a plugin's call, has no answer of its own."""
    s = _seed(with_keys=True)
    make_community_ban(s.user, s.community)

    result = join_community(None, s.user.id, s.community.id, SRC_PLG)

    assert result is None
    assert db.session.query(CommunityJoinRequest).count() == 0


def test_a_blocked_instance_join_async_returns_without_a_message(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    peer = _make_online(s)
    make_instance_block(s.user, peer)
    db.session.commit()

    result = join_community(True, s.user.id, s.community.id, SRC_PLD)

    assert result is None
    assert db.session.query(CommunityJoinRequest).count() == 0


def test_a_blocked_instance_with_an_unrecognized_src_falls_through_to_bare_return(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    peer = _make_online(s)
    make_instance_block(s.user, peer)
    db.session.commit()

    result = join_community(None, s.user.id, s.community.id, SRC_PLG)

    assert result is None
    assert db.session.query(CommunityJoinRequest).count() == 0


def test_leaving_a_remote_community_sends_an_undo(db_session, http_mock):
    """The Undo must name the id of the Follow that was sent, or the peer cannot match it. The request row that holds
    the id is deleted first, so the id has to be read before that.
    """
    s = _seed(local_community=False, with_keys=True)
    _make_online(s)
    request = make_community_join_request(s.user, s.community)
    expected_uuid = str(request.uuid)
    db.session.commit()
    route = _peer_route(http_mock)

    leave_community(None, s.user.id, s.community.id)

    assert db.session.query(CommunityJoinRequest).count() == 0
    undo = _sent_activity(route)
    assert undo['type'] == 'Undo'
    assert undo['object']['type'] == 'Follow'
    assert undo['object']['id'].endswith(expected_uuid)


def test_unfollowing_sends_an_undo_carrying_the_original_follow_id(db_session, http_mock):
    """As for a community: the Undo names the id of the Follow that was sent, read before its row is deleted."""
    s = _seed(with_keys=True)
    peer = make_instance('peer.example', software='lemmy')
    target = make_user(peer, 'target')
    target.ap_inbox_url = PEER_INBOX
    db.session.commit()
    request = make_user_follow_request(s.user, target)
    expected_uuid = str(request.uuid)
    db.session.commit()
    route = _peer_route(http_mock)

    unfollow_user(target.id, s.user.id, send_async=False)

    assert db.session.query(UserFollowRequest).count() == 0
    undo = _sent_activity(route)
    assert undo['type'] == 'Undo'
    assert undo['object']['type'] == 'Follow'
    assert undo['object']['id'].endswith(expected_uuid)


def test_leaving_a_local_community_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)
    make_community_join_request(s.user, s.community)
    db.session.commit()

    leave_community(None, s.user.id, s.community.id)

    assert db.session.query(ActivityPubLog).count() == 0
    assert db.session.query(CommunityJoinRequest).count() == 1


def test_leaving_an_offline_community_deletes_the_request_but_sends_nothing(
        db_session, http_mock):
    """The peer cannot be told, but the local row must still go."""
    s = _seed(local_community=False, with_keys=True)
    _make_online(s, online=False)
    make_community_join_request(s.user, s.community)
    db.session.commit()

    leave_community(None, s.user.id, s.community.id)

    assert db.session.query(CommunityJoinRequest).count() == 0
    assert db.session.query(ActivityPubLog).count() == 0


def test_leaving_a_community_on_a_blocked_instance_sends_nothing(
        db_session, http_mock):
    """The user's own block of the instance."""
    s = _seed(local_community=False, with_keys=True)
    peer = _make_online(s)
    make_instance_block(s.user, peer)
    make_community_join_request(s.user, s.community)
    db.session.commit()

    leave_community(None, s.user.id, s.community.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_leaving_a_community_on_a_banned_instance_sends_nothing(
        db_session, http_mock):
    """The site-wide ban."""
    s = _seed(local_community=False, with_keys=True)
    _make_online(s)
    make_banned_instance('peer.example')
    make_community_join_request(s.user, s.community)
    db.session.commit()

    leave_community(None, s.user.id, s.community.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_leave_community_reraises_rather_than_swallowing(db_session, http_mock):
    """A failure must reach Celery. An unknown community id is the cheapest way to cause one."""
    s = _seed(with_keys=True)

    with pytest.raises(Exception):
        leave_community(None, s.user.id, 999999)


def test_unfollowing_with_no_request_row_sends_a_gibberish_follow_id(
        db_session, http_mock):
    s = _seed(with_keys=True)
    peer = make_instance('peer.example', software='lemmy')
    target = make_user(peer, 'target')
    target.ap_inbox_url = PEER_INBOX
    db.session.commit()
    route = _peer_route(http_mock)

    unfollow_user(target.id, s.user.id, send_async=False)

    undo = _sent_activity(route)
    assert undo['type'] == 'Undo'
    assert undo['object']['type'] == 'Follow'


def test_unfollowing_a_local_user_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)
    target = make_user(s.instance, 'localtarget', local=True)
    db.session.commit()

    unfollow_user(target.id, s.user.id, send_async=False)

    assert db.session.query(UserFollowRequest).count() == 0
    assert db.session.query(ActivityPubLog).count() == 0


def test_unfollow_user_reraises_rather_than_swallowing(db_session, http_mock):
    """A failure must reach Celery. An unknown user id is the cheapest way to cause one."""
    s = _seed(with_keys=True)

    with pytest.raises(Exception):
        unfollow_user(999999, s.user.id, send_async=False)


def test_leaving_a_remote_feed_sends_an_undo(db_session, http_mock):
    """The Undo names the id of the Follow that was sent, read before its row is deleted."""
    s = _seed(with_keys=True)
    peer = make_instance('peer.example', software='lemmy')
    feed = make_feed(peer, 'peerfeed')
    feed.ap_inbox_url = PEER_INBOX
    db.session.commit()
    request = make_feed_join_request(s.user, feed)
    expected_uuid = str(request.uuid)
    db.session.commit()
    route = _peer_route(http_mock)

    leave_feed(None, s.user.id, feed.id)

    assert db.session.query(FeedJoinRequest).count() == 0
    undo = _sent_activity(route)
    assert undo['type'] == 'Undo'
    assert undo['object']['id'].endswith(expected_uuid)


def test_leaving_a_local_feed_sends_nothing(db_session, http_mock):
    s = _seed(with_keys=True)
    feed = make_local_feed('localfeed')
    db.session.commit()

    leave_feed(None, s.user.id, feed.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_leaving_an_online_feed_with_no_pending_request_still_sends_an_undo(db_session, http_mock):
    """With no request row to take the id from, the Undo names a made-up Follow id, so that the peer is still told."""
    s = _seed(with_keys=True)
    peer = make_instance('peer.example', software='lemmy')
    feed = make_feed(peer, 'peerfeed')
    feed.ap_inbox_url = PEER_INBOX
    db.session.commit()
    route = _peer_route(http_mock)

    leave_feed(None, s.user.id, feed.id)

    undo = _sent_activity(route)
    assert undo['type'] == 'Undo'
    assert undo['object']['type'] == 'Follow'


def test_leaving_an_offline_feed_with_no_pending_request_sends_nothing(
        db_session, http_mock):
    """The task's later `if not feed.instance.gone_forever` needs no test of its false side, and `follows.py` marks it
    `no branch`. `Instance.online()` is `not (dormant or gone_forever)`, so an instance that passed the online check is
    never gone.
    """
    peer = make_instance('peer.example', software='lemmy')
    peer.dormant = True
    feed = make_feed(peer, 'peerfeed')
    feed.ap_inbox_url = PEER_INBOX
    db.session.commit()
    s = _seed(with_keys=True)

    leave_feed(None, s.user.id, feed.id)

    assert db.session.query(FeedJoinRequest).count() == 0
    assert db.session.query(ActivityPubLog).count() == 0


def test_leave_feed_reraises_rather_than_swallowing(db_session, http_mock):
    """A failure must reach Celery, or a failed leave looks like a success. An unknown feed id is the cheapest way to
    cause one.
    """
    s = _seed(with_keys=True)

    with pytest.raises(Exception):
        leave_feed(None, s.user.id, 999999)
