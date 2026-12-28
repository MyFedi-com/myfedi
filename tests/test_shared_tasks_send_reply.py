"""`send_reply`, which tells other servers about a new or edited comment, and the tasks `make_reply` and `edit_reply`
that call it.

A community of ours sends an Announce to the instances that follow it. For a remote community, the author's Create goes
to its inbox. Then the instances of mentioned users get a copy, and the author's followers too if their microblog feed
carries comments.

The author of the parent post or comment is always a recipient, but gets no mention notification.

The tests read the request that was sent or the notifications made. Most that expect no delivery count the
`ActivityPubLog` rows, because every attempt writes one, even an attempt that fails.
"""

import json
import socket
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import NoResultFound

from app import db
from app.constants import NOTIF_MENTION, VISIBILITY_FOLLOWERS
from app.models import (
    ActivityPubLog, BannedInstances, CommunityBan, Emoji, Instance,
    Notification, PostReply, UserFlair, UserFollower,
)
from app.shared.tasks.notes import edit_reply, make_reply, send_reply
from app.user.utils import search_for_user
from app.utils import ap_datetime
from tests.factories import (
    make_community, make_community_ban, make_community_member, make_instance,
    make_instance_block, make_post, make_post_reply, make_user,
)


def _seed(body='a reply', with_parent_reply=False, local_community=True,
          with_keys=False):
    """A local author, a community, a post, a reply and its parent, all committed.

    The local instance is created first because `make_community` hardcodes `instance_id=1`. `local_community=False` sets
    `ap_profile_id` as well as `ap_id`: with `ap_id` alone, `Community.is_local()` stays true. Signing needs
    `with_keys=True`, which is off by default because making keys is slow.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'author', local=True, with_keys=with_keys)
    community = make_community('c1')
    post = make_post(community, user, ap_id='https://test.piefed.local/post/1')
    if with_parent_reply:
        parent = make_post_reply(post, user, body='the parent reply')
        reply = make_post_reply(post, user, body=body)
        reply.parent_id = parent.id
        reply.depth = 1
    else:
        parent = post
        reply = make_post_reply(post, user, body=body)
    if not local_community:
        community.ap_id = 'c1@peer.example'
        community.ap_profile_id = 'https://peer.example/c/c1'
        community.ap_public_url = 'https://peer.example/c/c1'
        community.ap_followers_url = 'https://peer.example/c/c1/followers'
        community.ap_domain = 'peer.example'
    db.session.commit()
    return SimpleNamespace(instance=instance, user=user, community=community,
                           post=post, reply=reply, parent=parent)


def _peer(domain='peer.example', software='lemmy'):
    """A remote Instance. Call it after `_seed()`, which needs instance id 1."""
    return make_instance(domain, software=software)


def _send(s, edit=False):
    """Send the reply. `send_reply` takes a `parent_id` only if the parent is a comment, not the post."""
    parent_id = s.parent.id if isinstance(s.parent, PostReply) else None
    return send_reply(s.reply.id, parent_id, edit=edit, session=db.session)


def _reauthor_the_parent(s, name='op'):
    """Give the reply's parent an author of its own, and return them. `_seed` uses one author for both, and the parent's
    author is never notified, which would hide whether the reply's author was skipped.
    """
    op = make_user(s.instance, name, local=True)
    s.parent.user_id = op.id
    db.session.commit()
    db.session.expire(s.parent)
    return op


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
    """
    _make_deliverable(s, inbox)
    return http_mock.post(inbox).respond(200, json={})


def _sent_activity(route, index=-1):
    """The JSON body of the request `route` captured, by default the most recent."""
    return json.loads(route.calls[index].request.content)


def _peer_instance(s):
    """The instance that `_make_deliverable` gave the community. A second `_peer()` would fail: domains are unique."""
    return db.session.get(Instance, s.community.instance_id)


def test_a_top_level_reply_names_the_post_as_its_inReplyTo(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    _send(s)

    assert _sent_activity(route)['object']['inReplyTo'] == s.post.public_url()


def test_a_nested_reply_names_its_parent_reply_as_its_inReplyTo(db_session, http_mock):
    s = _seed(with_parent_reply=True, local_community=False, with_keys=True)
    assert isinstance(s.parent, PostReply)
    route = _remote_inbox(s, http_mock)

    _send(s)

    assert _sent_activity(route)['object']['inReplyTo'] == s.parent.public_url()
    assert s.parent.public_url() != s.post.public_url()


def test_a_body_with_no_mentions_never_enters_the_scan_loop(db_session):
    s = _seed(body='a reply with no mentions in it at all')

    _send(s)

    assert Notification.query.count() == 0


def test_a_local_mention_resolves_and_is_notified(db_session):
    s = _seed(body='hello @mentioned@test.piefed.local')
    mentioned = make_user(s.instance, 'mentioned', local=True)
    assert len({s.user.id, mentioned.id}) == 2

    _send(s)

    notifications = Notification.query.filter_by(user_id=mentioned.id).all()
    assert len(notifications) == 1
    assert notifications[0].notif_type == NOTIF_MENTION
    assert notifications[0].subtype == 'comment_mention'


def test_a_remote_mention_resolves_and_reaches_the_delivered_tags(db_session, http_mock):
    """The tag shows that the user was found: a remote user gets no notification either way."""
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    remote = make_user(_peer_instance(s), 'remoteuser', local=False)
    s.reply.body = 'hello @remoteuser@peer.example'
    db.session.commit()

    _send(s)

    note = _sent_activity(route)['object']
    assert [t['href'] for t in note['tag']] == [s.user.public_url(),
                                                remote.public_url()]
    assert remote.public_url() in note['cc']
    assert Notification.query.filter_by(user_id=remote.id).count() == 0


def test_the_author_mentioning_themselves_is_never_looked_up(db_session):
    """The parent has another author here, so a notification for the reply's author would not be held back for being the
    parent's author.
    """
    s = _seed(body='hello @author@test.piefed.local')
    op = _reauthor_the_parent(s)
    assert op.id != s.user.id

    _send(s)

    assert Notification.query.count() == 0


def test_a_banned_remote_host_mention_is_swallowed_by_the_remote_except(db_session):
    """A lookup that fails must not stop the reply. A remote user gets no notification either way, so the test first
    checks that this lookup really raises.
    """
    s = _seed()
    db.session.add(BannedInstances(domain='peer.example', reason='test'))
    s.reply.body = 'hello @someone@peer.example'
    db.session.commit()

    with pytest.raises(Exception, match='peer.example is blocked'):
        search_for_user('someone@peer.example')

    _send(s)

    assert Notification.query.count() == 0


def test_an_unresolvable_local_mention_adds_no_recipient(db_session):
    """The parent has another author here, so that nobody is left out for being the parent's author."""
    s = _seed(body='hello @nobody@test.piefed.local')
    _reauthor_the_parent(s)

    _send(s)

    assert Notification.query.count() == 0


def test_a_mention_of_the_parent_author_is_deduped_against_the_seeded_recipient(
        db_session, http_mock):
    """The parent's author is a recipient before the body is read. The tag shows the duplicate, because the parent's
    author gets no notification either way.
    """
    s = _seed(local_community=False, with_keys=True)
    op = _reauthor_the_parent(s)
    s.reply.body = 'hello @op@test.piefed.local'
    db.session.commit()
    route = _remote_inbox(s, http_mock)

    _send(s)

    note = _sent_activity(route)['object']
    assert [t['href'] for t in note['tag']] == [op.public_url()]


def test_the_same_local_user_mentioned_twice_is_added_once(db_session):
    s = _seed(body='@mentioned@test.piefed.local and again @mentioned@test.piefed.local')
    mentioned = make_user(s.instance, 'mentioned', local=True)
    assert mentioned.ap_id is None

    _send(s)

    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1


def test_the_same_remote_user_mentioned_twice_is_added_once(db_session, http_mock):
    """The tag shows the duplicate, because a remote user gets no notification."""
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    remote = make_user(_peer_instance(s), 'remoteuser', local=False)
    assert remote.ap_id == 'remoteuser@peer.example'
    s.reply.body = '@remoteuser@peer.example and again @remoteuser@peer.example'
    db.session.commit()

    _send(s)

    note = _sent_activity(route)['object']
    assert [t['href'] for t in note['tag']] == [s.user.public_url(),
                                                remote.public_url()]


def test_two_different_local_users_are_both_added(db_session):
    s = _seed(body='@alpha@test.piefed.local and @beta@test.piefed.local')
    alpha = make_user(s.instance, 'alpha', local=True)
    beta = make_user(s.instance, 'beta', local=True)
    assert len({s.user.id, alpha.id, beta.id}) == 3

    _send(s)

    assert Notification.query.filter_by(user_id=alpha.id).count() == 1
    assert Notification.query.filter_by(user_id=beta.id).count() == 1


def test_a_none_body_is_scanned_by_the_guarded_shared_helper(db_session, http_mock):
    """The column may be NULL."""
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    s.reply.body = None
    db.session.commit()

    _send(s)

    assert _sent_activity(route)['object']['source']['content'] is None


def test_an_empty_body_scans_cleanly_and_still_delivers(db_session, http_mock):
    s = _seed(body='', local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    _send(s)

    assert _sent_activity(route)['object']['source']['content'] == ''


def test_a_private_community_does_not_federate_the_reply(db_session):
    """`local_only` stays False, or the test would pass without the check for `private`."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.private = True
    s.community.local_only = False
    db.session.commit()

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_non_private_community_of_the_same_shape_does_federate(db_session):
    """Without this, the test above would pass if nothing were ever sent."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.private = False
    s.community.local_only = False
    db.session.commit()

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 1


def test_a_remote_recipient_is_never_notified(db_session):
    s = _seed(body='hello @remoteuser@peer.example')
    peer = _peer()
    remote = make_user(peer, 'remoteuser', local=False)
    assert remote.ap_id == 'remoteuser@peer.example'

    _send(s)

    assert Notification.query.filter_by(user_id=remote.id).count() == 0


def test_a_mention_of_the_parents_author_is_excluded_but_a_third_party_is_notified(
        db_session):
    """The third user shows that not everyone was skipped."""
    s = _seed()
    op = _reauthor_the_parent(s)
    third = make_user(s.instance, 'third', local=True)
    s.reply.body = 'hello @op@test.piefed.local and @third@test.piefed.local'
    db.session.commit()

    _send(s)

    assert Notification.query.filter_by(user_id=op.id).count() == 0
    assert Notification.query.filter_by(user_id=third.id).count() == 1


def test_edit_true_creates_once_then_skips_a_duplicate_on_the_second_call(
        db_session):
    s = _seed(body='hello @mentioned@test.piefed.local')
    mentioned = make_user(s.instance, 'mentioned', local=True)

    _send(s, edit=True)
    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1

    _send(s, edit=True)
    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1


def test_edit_false_never_checks_for_an_existing_notification_and_duplicates(
        db_session):
    """Only an edit looks for an existing notification."""
    s = _seed(body='hello @mentioned@test.piefed.local')
    mentioned = make_user(s.instance, 'mentioned', local=True)

    _send(s, edit=True)
    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1

    _send(s, edit=False)
    assert Notification.query.filter_by(user_id=mentioned.id).count() == 2


def test_targets_data_records_post_comment_and_falls_back_to_username(
        db_session):
    s = _seed(body='hello @mentioned@test.piefed.local')
    mentioned = make_user(s.instance, 'mentioned', local=True)
    assert s.user.ap_id is None

    _send(s)

    notification = Notification.query.filter_by(user_id=mentioned.id).one()
    assert notification.targets == {
        'gen': '0',
        'post_id': s.post.id,
        'author_id': s.user.id,
        'author_user_name': s.user.user_name,
        'comment_id': s.reply.id,
        'comment_body': s.reply.body,
    }


def test_targets_data_uses_the_authors_ap_id_when_present(db_session):
    """A remote author is recorded by address, not by bare name."""
    s = _seed(body='hello @mentioned@test.piefed.local')
    _reauthor_the_parent(s)
    mentioned = make_user(s.instance, 'mentioned', local=True)
    s.user.ap_id = 'author@elsewhere.example'
    db.session.commit()

    _send(s)

    notification = Notification.query.filter_by(user_id=mentioned.id).one()
    assert notification.targets['author_user_name'] == 'author@elsewhere.example'


def test_a_notified_recipients_unread_count_is_incremented(db_session):
    s = _seed(body='hello @mentioned@test.piefed.local')
    mentioned = make_user(s.instance, 'mentioned', local=True)
    before = mentioned.unread_notifications

    _send(s)

    db.session.refresh(mentioned)
    assert mentioned.unread_notifications == before + 1


def test_a_local_only_community_does_not_federate_the_reply(db_session):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.local_only = True
    db.session.commit()

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_dormant_instance_does_not_federate_the_reply(db_session):
    """`dormant` and `gone_forever` each take an instance offline, so each has its own test."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.instance.dormant = True
    db.session.commit()

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_gone_forever_instance_does_not_federate_the_reply(db_session):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.instance.gone_forever = True
    db.session.commit()

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_banned_author_does_not_federate_the_reply(db_session):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    make_community_ban(s.user, s.community)

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_blocked_remote_instance_does_not_federate_the_reply(db_session):
    """The check of `is_local()` guards the seed: with a local community, this block would not be looked at."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    assert s.community.is_local() is False
    make_instance_block(s.user, s.community.instance)

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_banned_remote_instance_does_not_federate_the_reply(db_session):
    """The check of `is_local()` guards the seed: with a local community, this ban would not be looked at."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    assert s.community.is_local() is False
    db.session.add(BannedInstances(domain=s.community.instance.domain, reason='test'))
    db.session.commit()

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_local_community_skips_the_remote_instance_checks_entirely(db_session):
    """The local instance is blocked and banned here, which would stop the reply if a local community were checked like
    a remote one. The copy for the mentioned user shows that it was not stopped.
    """
    s = _seed(body='hello @remoteuser@peer.example', with_keys=True)
    assert s.community.is_local() is True
    make_instance_block(s.user, s.instance)
    db.session.add(BannedInstances(domain=s.instance.domain, reason='test'))
    peer = _peer()
    peer.inbox = 'https://peer.example/inbox'
    make_user(peer, 'remoteuser', local=False)
    db.session.commit()

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 1


def test_the_note_carries_its_full_key_set_and_a_mentions_tag_and_cc_entries(
        db_session, http_mock):
    """`distinguished` and `flair` get values that are not their defaults."""
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    mentioned = make_user(_peer_instance(s), 'remoteuser', local=False)
    s.reply.body = 'hello @remoteuser@peer.example'
    s.reply.distinguished = True
    db.session.add(UserFlair(user_id=s.user.id, community_id=s.community.id,
                             flair='bronze'))
    db.session.commit()

    _send(s)

    note = _sent_activity(route)['object']
    assert set(note.keys()) == {
        'id', 'url', 'type', 'attributedTo', 'to', 'cc', 'tag', 'audience',
        'content', 'mediaType', 'source', 'inReplyTo', 'published',
        'language', 'contentMap', 'distinguished', 'flair',
    }
    assert [t['href'] for t in note['tag']] == [s.user.public_url(),
                                                mentioned.public_url()]
    assert note['cc'] == [s.community.public_url(), s.user.public_url(),
                          mentioned.public_url()]
    assert note['published'] == ap_datetime(s.reply.posted_at)
    assert note['distinguished'] is True
    assert note['flair'] == 'bronze'


def test_the_note_has_only_the_seeded_recipient_without_a_mention(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    _send(s)

    note = _sent_activity(route)['object']
    assert note['tag'] == [{'href': s.user.public_url(),
                            'name': s.user.mention_tag(),
                            'type': 'Mention'}]
    assert note['cc'] == [s.community.public_url(), s.user.public_url()]


def test_replys_tags_for_activitypub_extend_the_mention_tags(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    db.session.add(Emoji(token=':smile:', url='https://cdn.example/smile.png',
                         instance_id=s.instance.id))
    s.reply.body = 'hello :smile:'
    db.session.commit()

    _send(s)

    note = _sent_activity(route)['object']
    assert [t['type'] for t in note['tag']] == ['Mention', 'Emoji']
    assert note['tag'][-1]['name'] == ':smile:'


def test_edit_false_builds_a_create_activity_and_omits_updated(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    _send(s, edit=False)

    activity = _sent_activity(route)
    assert 'updated' not in activity['object']
    assert '/activities/create/' in activity['id']
    assert '/activities/update/' not in activity['id']
    assert activity['type'] == 'Create'


def test_edit_true_builds_an_update_activity_and_adds_updated(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    _send(s, edit=True)

    activity = _sent_activity(route)
    note = activity['object']
    assert 'updated' in note
    assert note['updated'].endswith('+00:00')
    assert note['updated'] != note['published']
    assert '/activities/update/' in activity['id']
    assert '/activities/create/' not in activity['id']
    assert activity['type'] == 'Update'


def _key_id_of(route, index=-1):
    """The `keyId` the request was signed with. It is the only sign of who signed, because nothing here verifies the
    signature.
    """
    return route.calls[index].request.headers['signature'].split('"')[1]


def _community_follower(s, http_mock=None, domain='fan.example',
                        member_name='fan', with_inbox=True, dormant=False):
    """A remote instance that follows the community through one member, and the route its deliveries arrive at.

    The community borrows the author's keys, which saves generating a second pair. `route` is None without `http_mock`
    or an inbox.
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


def test_a_local_community_announces_to_a_following_instance(db_session, http_mock):
    """Unlike the Create for a remote community, the Announce is signed by the community. The Create inside it must not
    have an `@context` of its own.
    """
    s = _seed(with_keys=True)
    assert s.community.is_local() is True
    fan = _community_follower(s, http_mock)

    _send(s)

    announce = _sent_activity(fan.route)
    assert announce['type'] == 'Announce'
    assert announce['actor'] == s.community.public_url()
    assert announce['object']['type'] == 'Create'
    assert '@context' not in announce['object']
    assert _key_id_of(fan.route) == s.community.public_url() + '#main-key'
    assert _key_id_of(fan.route) != s.user.public_url() + '#main-key'


def test_a_follower_instance_with_no_inbox_is_skipped(db_session):
    """The log shows that nothing was tried: a send to a missing inbox makes no request, but it does write a row."""
    s = _seed(with_keys=True)
    _community_follower(s, with_inbox=False)

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_follower_instance_the_author_has_blocked_is_skipped(db_session):
    s = _seed(with_keys=True)
    fan = _community_follower(s)
    make_instance_block(s.user, fan.instance)

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_follower_instance_that_is_banned_is_skipped(db_session):
    s = _seed(with_keys=True)
    fan = _community_follower(s)
    db.session.add(BannedInstances(domain=fan.instance.domain, reason='test'))
    db.session.commit()

    _send(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_mentioned_recipient_on_a_new_domain_gets_a_forwarded_copy(
        db_session, http_mock):
    """The community has no followers, so this copy is the only delivery. `@context` is last because it was removed and
    added again. That does not show who added it: `post_request` would put it in the same place.
    """
    s = _seed(body='hello @remoteuser@peer.example', with_keys=True)
    assert s.community.is_local() is True
    peer = _peer()
    peer.inbox = 'https://peer.example/inbox'
    make_user(peer, 'remoteuser', local=False)
    db.session.commit()
    route = http_mock.post(peer.inbox).respond(200, json={})

    _send(s)

    body = _sent_activity(route)
    assert list(body.keys()) == ['id', 'type', 'actor', 'object', 'to', 'cc',
                                 'audience', '@context']
    assert _key_id_of(route) == s.user.public_url() + '#main-key'


def test_a_mentioned_recipient_on_an_already_sent_domain_gets_no_second_copy(
        db_session, http_mock):
    """The Announce has already gone to this instance."""
    s = _seed(body='hello @remoteuser@fan.example', with_keys=True)
    fan = _community_follower(s, http_mock)
    make_user(fan.instance, 'remoteuser', local=False)
    db.session.commit()

    _send(s)

    assert fan.route.call_count == 1
    assert db.session.query(ActivityPubLog).count() == 1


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


def test_make_reply_delivers_a_create(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    make_reply(None, s.reply.id, None)

    assert _sent_activity(route)['type'] == 'Create'


def test_edit_reply_delivers_an_update(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    edit_reply(None, s.reply.id, None)

    assert _sent_activity(route)['type'] == 'Update'


def test_make_reply_rolls_back_and_closes_when_send_reply_raises(
        db_session, monkeypatch):
    s = _seed()
    record = _recording_task_session(monkeypatch)

    with pytest.raises(NoResultFound):
        make_reply(None, s.reply.id + 1000, None)

    assert record.calls == ['rollback', 'close']


def test_edit_reply_rolls_back_and_closes_when_send_reply_raises(
        db_session, monkeypatch):
    s = _seed()
    record = _recording_task_session(monkeypatch)

    with pytest.raises(NoResultFound):
        edit_reply(None, s.reply.id + 1000, None)

    assert record.calls == ['rollback', 'close']


def test_make_reply_closes_the_session_on_the_happy_path(
        db_session, http_mock, monkeypatch):
    """Without this, a session closed only after an error would pass."""
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    record = _recording_task_session(monkeypatch)

    make_reply(None, s.reply.id, None)

    assert record.calls == ['close']


@pytest.fixture
def sent(monkeypatch):
    """The inbox and activity type of each delivery, recorded in place of signing and sending it."""
    deliveries = []
    monkeypatch.setattr('app.shared.tasks.notes.send_post_request',
                        lambda inbox, activity, *args, **kwargs: deliveries.append((inbox, activity['type'])))
    return deliveries


def _follower_on(s, domain, software='mastodon'):
    """Give the author a follower on a new remote instance at `domain`, and return its inbox."""
    instance = make_instance(domain, software=software)
    instance.inbox = f'https://{domain}/inbox'
    fan = make_user(instance, f'fan{instance.id}')
    db.session.add(UserFollower(local_user_id=s.user.id, remote_user_id=fan.id, is_inward=True, is_accepted=True))
    db.session.commit()
    return instance.inbox


@pytest.mark.parametrize('feed', ['microblog', 'community'])
def test_a_feed_without_replies_keeps_a_comment_from_the_followers(db_session, sent, feed):
    s = _seed()
    s.user.microblog_feed = feed
    _follower_on(s, 'mastodon.example')

    _send(s)

    assert sent == []


def test_a_feed_of_all_activity_sends_a_comment_to_the_followers(db_session, sent):
    s = _seed()
    s.user.microblog_feed = 'all'
    inbox = _follower_on(s, 'mastodon.example')

    _send(s)

    assert sent == [(inbox, 'Create')]


def test_an_edited_comment_reaches_the_followers_as_an_update(db_session, sent):
    s = _seed()
    s.user.microblog_feed = 'all'
    inbox = _follower_on(s, 'mastodon.example')

    _send(s, edit=True)

    assert sent == [(inbox, 'Update')]


def test_a_piefed_follower_host_is_left_out_as_for_a_post(db_session, sent):
    """PieFed shows comments in their threads."""
    s = _seed()
    s.user.microblog_feed = 'all'
    _follower_on(s, 'piefed.example', software='piefed')

    _send(s)

    assert sent == []


def test_a_follower_host_the_author_blocked_is_left_out(db_session, sent):
    s = _seed()
    s.user.microblog_feed = 'all'
    _follower_on(s, 'blocked.example')
    make_instance_block(s.user, Instance.query.filter_by(domain='blocked.example').one())

    _send(s)

    assert sent == []


def test_a_follower_host_that_had_the_announce_is_not_sent_it_twice(db_session, sent):
    s = _seed()
    s.user.microblog_feed = 'all'
    inbox = _follower_on(s, 'mastodon.example')
    member = make_user(Instance.query.filter_by(domain='mastodon.example').one(), 'member')
    make_community_member(member, s.community)

    _send(s)

    assert sent == [(inbox, 'Announce')]


def test_a_followers_only_comment_reaches_the_followers_whatever_the_feed(db_session, sent):
    """The author addressed it to their followers, so their feed setting does not limit it."""
    s = _seed()
    s.user.microblog_feed = 'microblog'
    s.reply.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    inbox = _follower_on(s, 'mastodon.example')

    _send(s)

    assert sent == [(inbox, 'Create')]


@pytest.mark.parametrize('unreachable', ['blocked', 'banned', 'no inbox', 'dormant'])
def test_a_publicly_mentioned_person_is_not_sent_a_reply_their_host_may_not_have(db_session, sent, unreachable):
    """The same rule as for the author's followers; a second mention, on a host in good order, still gets its copy."""
    s = _seed(body='hello @someone@peer.example and @other@fine.example')
    peer, fine = _peer(), _peer('fine.example')
    peer.inbox, fine.inbox = 'https://peer.example/inbox', 'https://fine.example/inbox'
    make_user(peer, 'someone')
    make_user(fine, 'other')
    if unreachable == 'blocked':
        make_instance_block(s.user, peer)
    elif unreachable == 'no inbox':
        peer.inbox = None
    elif unreachable == 'dormant':
        peer.dormant = True
    elif unreachable == 'banned':
        db.session.add(BannedInstances(domain='peer.example', reason='test'))
    db.session.commit()

    _send(s)

    assert [inbox for inbox, _type in sent] == ['https://fine.example/inbox']
