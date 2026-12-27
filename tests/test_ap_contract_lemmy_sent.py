"""The activities we deliver to a Lemmy server are ones its inbox can act on, apart from three it has no use for: a
profile Update, a Reject and a person's boost.

Each is produced by driving the code that sends it, and captured where it is signed
(`HttpSignature.signed_request`). The scenarios and `peer_world` are shared with the Mastodon, Mbin and
PeerTube tests.

Lemmy 0.19's shared inbox parses a delivery in two stages. The first, `SharedInboxActivities`, ends in a
catch-all that takes almost anything with an id and an actor; the second parses that as
`AnnouncableActivities`. `lemmy_inbox` follows both.
"""
import json
from types import SimpleNamespace

import pytest

from app import db
from app.activitypub.signature import HttpSignature
from app.chat.util import send_message
from app.constants import SRC_WEB
from app.models import CommunityMember, Conversation, UserFollower
from app.activitypub.routes import process_inbox_request
from app.shared.tasks import adds, blocks, boosts, deletes, flags, follows, groups, likes, locks, notes, pages, people, \
    removes
from app.federation_urls import community_target
from tests.ap_peer_contract import check, contract
from tests.factories import make_community, make_community_ban, make_instance, make_post, make_post_reply, make_user
from tests.test_actor_profiles import seed_actors

SERVER = 'https://test.piefed.local'
LEMMY = 'lemmy.example'
# SharedInboxActivities' variants before its raw catch-all, in serde's order (activity_lists.rs)
NAMED = ('Follow', 'AcceptFollow', 'UndoFollow', 'CreateOrUpdateChatMessage', 'Report', 'AnnounceActivity')


# The document each path serves, ours and the Lemmy world's: (prefix, number of path segments, Lemmy type)
SERVES = (('u', 2, 'Person'), ('users', 2, 'Person'), ('c', 2, 'Group'), ('post', 2, 'Page'),
          ('comment', 2, 'Note'), ('private_message', 2, 'ChatMessage'), ('actor', 1, 'Instance'))


# The references Lemmy's handlers fetch. Addressing (`to`, `cc`) is only parsed.
FETCHED = ('actor', 'object', 'inReplyTo', 'attributedTo')


def resolve(url: str, path: str) -> str | None:
    """The Lemmy type of the document at `url`, when Lemmy fetches the reference at `path` and the url is an
    actor or object of ours or of the Lemmy world; None for anything else.
    """
    if path.rsplit('.', 1)[-1] not in FETCHED:
        return None
    host, _, path = url.removeprefix('https://').partition('/')
    if host not in (SERVER.removeprefix('https://'), LEMMY):
        return None
    segments = [segment for segment in path.split('/') if segment]
    if not segments:
        return 'Instance'
    return next((kind for prefix, count, kind in SERVES if segments[0] == prefix and len(segments) == count), None)


def lemmy_inbox(activity: dict) -> list[str]:
    """What stops Lemmy 0.19's shared inbox acting on `activity`: [] when nothing does."""
    lemmy = contract('lemmy')
    for kind in NAMED:
        refusals, losses = check(activity, kind, lemmy, resolve=resolve)
        if not refusals:
            if kind == 'AnnounceActivity' and isinstance(activity.get('object'), dict):
                inner = check(activity['object'], 'AnnouncableActivities', lemmy, resolve=resolve)
                return [f'(announced) {problem}' for problem in inner[0] + inner[1]] + losses
            return losses
    refusals, losses = check(activity, 'RawAnnouncableActivities', lemmy)
    if refusals:
        return [f'matches no SharedInboxActivities variant: {refusals}']
    refusals, losses = check(activity, 'AnnouncableActivities', lemmy, resolve=resolve)
    return refusals + losses


class Deliveries(list):
    """(inbox, body) for each signed POST. `signers` holds each one's key id, in the same order."""

    def __init__(self):
        super().__init__()
        self.signers = []


@pytest.fixture
def sent(monkeypatch):
    """Every signed POST, each body copied as it was serialized, because callers go on changing the dict. A
    signed GET fails the test.
    """
    deliveries = Deliveries()

    def signed_request(uri, body, private_key, key_id, content_type='application/activity+json', method='post',
                       timeout=10, send_via_async=False, **_signature):
        assert method == 'post', f'fetched {uri}'
        deliveries.append((uri, json.loads(json.dumps(body))))
        deliveries.signers.append(key_id)
        if send_via_async:
            return uri, {}, json.dumps(body).encode()
        return SimpleNamespace(status_code=202, text='', close=lambda: None)

    monkeypatch.setattr(HttpSignature, 'signed_request', staticmethod(signed_request))
    monkeypatch.setattr('app.activitypub.signature.publish_async_posts', lambda signed: None)
    return deliveries


@pytest.fixture
def world(app, db_session):
    return peer_world(app, LEMMY, 'lemmy', 'lemmybooks', '/c/lemmybooks/featured', '/c/lemmybooks/moderators')


def peer_world(app, host: str, software: str, name: str, featured: str, moderators: str) -> SimpleNamespace:
    """alice, a local member, in a community on `host` (a `software` server) where bob posts; and a local
    community that server follows, so what happens there is Announced to it. `featured` and `moderators` are
    the paths of the remote community's collections.
    """
    seed_actors()
    peer = make_instance(host)
    peer.software, peer.inbox = software, f'https://{host}/inbox'
    alice = make_user(None, 'alice', local=True, with_keys=True)
    alice.ap_profile_id = alice.ap_public_url = f'{SERVER}/u/alice'
    bob = make_user(peer, 'bob', with_keys=True)
    remote = make_community(name=name, host=host)
    remote.instance_id, remote.ap_id, remote.ap_inbox_url = peer.id, f'{name}@{host}', peer.inbox
    local = make_community(name='books')
    local.public_key, local.private_key = alice.public_key, alice.private_key
    for community in (remote, local):
        db.session.add(CommunityMember(user_id=alice.id, community_id=community.id, is_moderator=community is local))
    db.session.add(CommunityMember(user_id=bob.id, community_id=local.id))
    bobs_post = make_post(remote, bob, f'https://{host}/post/1', title='bob writes')
    db.session.commit()
    return SimpleNamespace(app=app, host=host, peer=peer, alice=alice, bob=bob, remote=remote, local=local,
                           bobs_post=bobs_post, featured=f'https://{host}{featured}',
                           moderators=f'https://{host}{moderators}')


def delivered(sent, host: str) -> list[dict]:
    """The bodies sent to `host`; fails when there are none."""
    bodies = [body for uri, body in sent if uri.startswith(f'https://{host}/')]
    assert bodies, f'nothing was delivered to {host}: {[uri for uri, _ in sent]}'
    return bodies


def _to_lemmy(sent) -> list[dict]:
    return delivered(sent, LEMMY)


def _readable(sent):
    for body in _to_lemmy(sent):
        problems = lemmy_inbox(body)
        assert not problems, f'Lemmy 0.19 cannot act on our {body.get("type")}: {problems}\n{json.dumps(body)[:800]}'


def _alices_post(world, community):
    post = make_post(community, world.alice, None, title='alice writes')
    post.body = 'some **text**'
    post.ap_id = f'{SERVER}/post/{post.id}'
    post.body_html = '<p>some <strong>text</strong></p>'
    db.session.commit()
    return post


def _alices_reply(world, post):
    reply = make_post_reply(post, world.alice, body='a reply')
    reply.ap_id = f'{SERVER}/comment/{reply.id}'
    reply.body_html = '<p>a reply</p>'
    db.session.commit()
    return reply


def _votes(world):
    for undo, direction in ((None, 'upvote'), (None, 'downvote'), ('Like', 'upvote')):
        likes.vote_for_post(False, world.alice.id, world.bobs_post.id, undo, direction)
    reply = make_post_reply(world.bobs_post, world.bob)
    reply.ap_id = f'https://{world.host}/comment/1'
    db.session.commit()
    for undo, direction in ((None, 'upvote'), ('Like', 'upvote')):
        likes.vote_for_reply(False, world.alice.id, reply.id, undo, direction)


def _post_edit_delete_restore(world, community):
    post = _alices_post(world, community)
    pages.make_post(False, post.id)
    pages.edit_post(False, post.id)
    deletes.delete_post(False, world.alice.id, post.id, reason='spam')
    deletes.restore_post(False, world.alice.id, post.id)


def _reply_edit_delete_restore(world, post):
    reply = _alices_reply(world, post)
    notes.make_reply(False, reply.id, None)
    notes.edit_reply(False, reply.id, None)
    deletes.delete_reply(False, world.alice.id, reply.id)
    deletes.restore_reply(False, world.alice.id, reply.id)


def _reports(world):
    flags.report_post(False, world.alice.id, world.bobs_post.id, 'spam', [world.peer.id])


def _membership(world, app):
    with app.test_request_context():   # join_community flashes its outcome
        follows.join_community(False, world.alice.id, world.remote.id, SRC_WEB)
        follows.leave_community(False, world.alice.id, world.remote.id)


def _person_follow(world):
    follows.follow_user(world.bob.id, world.alice.id, send_async=False)
    follows.unfollow_user(world.bob.id, world.alice.id, send_async=False)


def _private_message(world):
    conversation = Conversation(user_id=world.alice.id)
    db.session.add(conversation)
    db.session.flush()
    conversation.members.append(world.alice)
    conversation.members.append(world.bob)
    db.session.commit()
    message = send_message('a message', conversation.id, user=world.alice)
    deletes.delete_pm(False, message.id)
    deletes.restore_pm(False, message.id)


def _moderation_in_our_community(world):
    """What a moderator of our community does, Announced to the Lemmy server that follows it."""
    post = _alices_post(world, world.local)
    pages.make_post(False, post.id)
    locks.lock_post(False, world.alice.id, post.id)
    locks.unlock_post(False, world.alice.id, post.id)
    adds.sticky_post(False, world.alice.id, post.id)
    removes.unsticky_post(False, world.alice.id, post.id)
    adds.add_mod(False, world.alice.id, world.bob.id, world.local.id)
    removes.remove_mod(False, world.alice.id, world.bob.id, world.local.id)
    blocks.ban_from_community(False, world.bob.id, world.alice.id, world.local.id, None, 'rude')
    blocks.unban_from_community(False, world.bob.id, world.alice.id, world.local.id, None, 'sorry')
    groups.edit_community(False, world.alice.id, world.local.id)


def _votes_in_our_community(world):
    post = make_post(world.local, world.bob, f'https://{world.host}/post/2', title='bob writes here')
    db.session.commit()
    likes.vote_for_post(False, world.alice.id, post.id, None, 'upvote')
    likes.vote_for_post(False, world.alice.id, post.id, 'Like', 'upvote')


def _profile_update(world):
    """Sent to the servers of the people who follow alice: bob, on Lemmy."""
    db.session.add(UserFollower(local_user_id=world.alice.id, remote_user_id=world.bob.id, is_accepted=True))
    db.session.commit()
    people.update_person(False, world.alice.id)


def _follow_from_lemmy(world, community=None):
    """bob's Follow of our community, through our real inbox processing, which answers it."""
    community = community or world.local
    process_inbox_request({'@context': 'https://www.w3.org/ns/activitystreams',
                           'id': f'https://{world.host}/activities/follow/{community.id}', 'type': 'Follow',
                           'actor': world.bob.ap_profile_id, 'object': community.ap_profile_id,
                           'to': [community.ap_profile_id]}, store_ap_json=False)


def _follow_from_a_banned_lemmy_user(world):
    make_community_ban(world.bob, world.local, banned_by=world.alice)
    _follow_from_lemmy(world)


def _moderation_in_a_lemmy_community(world):
    """alice moderates bob's Lemmy community: what she does there goes to it, for it to Announce."""
    db.session.query(CommunityMember).filter_by(user_id=world.alice.id, community_id=world.remote.id).update(
        {'is_moderator': True})
    world.remote.ap_featured_url, world.remote.ap_moderators_url = world.featured, world.moderators
    db.session.commit()
    post = world.bobs_post
    locks.lock_post(False, world.alice.id, post.id)
    locks.unlock_post(False, world.alice.id, post.id)
    adds.sticky_post(False, world.alice.id, post.id)
    removes.unsticky_post(False, world.alice.id, post.id)
    deletes.delete_post(False, world.alice.id, post.id, reason='off topic')
    deletes.restore_post(False, world.alice.id, post.id)
    blocks.ban_from_community(False, world.bob.id, world.alice.id, world.remote.id, None, 'rude')
    blocks.unban_from_community(False, world.bob.id, world.alice.id, world.remote.id, None, 'sorry')


def _boost(world):
    """A boost of bob's post goes to his server (and to the servers of alice's followers: none here)."""
    boosts.send_boost(world.alice.id, world.bobs_post.id, undo=False)
    boosts.send_boost(world.alice.id, world.bobs_post.id, undo=True)


A, U = 'Announce', 'Undo'
# scenario -> (what drives it, the (type, its object's type) of each delivery to Lemmy, in order)
SCENARIOS = {
    'votes on a Lemmy post and comment': (_votes, [
        ('Like', None), ('Dislike', None), (U, 'Like'), ('Like', None), (U, 'Like')]),
    'a post in a Lemmy community, edited, deleted and restored': (lambda w: _post_edit_delete_restore(w, w.remote), [
        ('Create', 'Page'), ('Update', 'Page'), ('Delete', 'Tombstone'), (U, 'Delete')]),
    'a comment on a Lemmy post, edited, deleted and restored': (lambda w: _reply_edit_delete_restore(w, w.bobs_post), [
        ('Create', 'Note'), ('Update', 'Note'), ('Delete', 'Tombstone'), (U, 'Delete')]),
    'a post in our community, Announced': (lambda w: _post_edit_delete_restore(w, w.local), [
        (A, 'Create'), (A, 'Update'), (A, 'Delete'), (A, U)]),
    'a comment in our community, Announced': (lambda w: _reply_edit_delete_restore(w, _alices_post(w, w.local)), [
        (A, 'Create'), (A, 'Update'), (A, 'Delete'), (A, U)]),
    'votes in our community, Announced, and to the author': (_votes_in_our_community, [
        (A, 'Like'), ('Like', None), (A, U), (U, 'Like')]),
    'a report of a Lemmy post': (_reports, [('Flag', None)]),
    'joining and leaving a Lemmy community': (lambda w: _membership(w, w.app), [('Follow', None), (U, 'Follow')]),
    'following and unfollowing a Lemmy user': (_person_follow, [('Follow', None), (U, 'Follow')]),
    'a private message to a Lemmy user, deleted and restored': (_private_message, [
        ('Create', 'ChatMessage'), ('Delete', 'Tombstone'), (U, 'Delete')]),
    'a Lemmy user follows our community: Accept': (_follow_from_lemmy, [('Accept', 'Follow')]),
    'moderation in a Lemmy community': (_moderation_in_a_lemmy_community, [
        ('Lock', None), (U, 'Lock'), ('Add', None), ('Remove', None), ('Delete', 'Tombstone'), (U, 'Delete'),
        ('Block', None), (U, 'Block')]),
    'moderation in our community, Announced': (_moderation_in_our_community, [
        (A, 'Create'), (A, 'Lock'), (A, U), (A, 'Add'), (A, 'Remove'), (A, 'Add'), (A, 'Remove'), (A, 'Block'),
        (A, U), (A, 'Update')]),
}


@pytest.mark.parametrize('scenario', SCENARIOS)
def test_lemmy_can_act_on_what_we_send(app, world, sent, scenario):
    drive, expected = SCENARIOS[scenario]
    drive(world)
    assert [(body['type'], body['object'].get('type') if isinstance(body['object'], dict) else None)
            for body in _to_lemmy(sent)] == expected
    _readable(sent)


def test_lemmy_has_no_use_for_a_profile_update(app, world, sent):
    """A known limit, harmless: Lemmy 0.19 takes no Update of a Person in any inbox, as it refetches profiles
    instead. Mastodon and others read it.
    """
    _profile_update(world)
    [update] = _to_lemmy(sent)
    assert lemmy_inbox(update) == ['$: matches no variant of AnnouncableActivities; closest, UpdateCommunity: '
                                   '$.object.type: "Person" is not one of [\'Group\'] (GroupType)']


def test_an_add_or_remove_targets_the_collection_our_community_publishes(app, world):
    """No creation path stores a local community's `ap_featured_url`, and every peer refuses a missing target,
    so the target is the id the Group document publishes.
    """
    assert world.local.ap_featured_url is None
    assert community_target(world.local, 'featured') == f'{SERVER}/c/books/featured'
    assert community_target(world.local, 'moderators') == f'{SERVER}/c/books/moderators'
    world.remote.ap_featured_url = f'https://{LEMMY}/c/lemmybooks/featured'
    world.remote.ap_moderators_url = f'https://{LEMMY}/c/lemmybooks/moderators'
    assert community_target(world.remote, 'featured') == world.remote.ap_featured_url
    assert community_target(world.remote, 'moderators') == world.remote.ap_moderators_url


LIKE = {'id': f'{SERVER}/activities/like/1', 'type': 'Like', 'actor': f'{SERVER}/u/alice',
        'object': f'https://{LEMMY}/post/1'}


@pytest.mark.parametrize('activity, problems', [
    (LIKE, []),
    ({**LIKE, 'object': None}, ['$: matches no variant of AnnouncableActivities; closest, Vote: $.object: not a URL '
                                'string: null']),
    ({'type': 'Like'}, ["matches no SharedInboxActivities variant: ['$.id: missing', '$.actor: missing']"]),
    ({'id': f'{SERVER}/activities/announce/1', 'type': 'Announce', 'actor': f'{SERVER}/c/books',
      'to': ['https://www.w3.org/ns/activitystreams#Public'], 'cc': [], 'object': {**LIKE, 'object': 5}},
     ['(announced) $: matches no variant of AnnouncableActivities; closest, Vote: $.object: not a URL string: 5']),
    ({'id': f'{SERVER}/activities/announce/1', 'type': 'Announce', 'actor': f'{SERVER}/c/books',
      'to': ['https://www.w3.org/ns/activitystreams#Public'], 'cc': [], 'object': f'{SERVER}/activities/like/1'}, []),
])
def test_lemmy_inbox_follows_both_stages(activity, problems):
    assert lemmy_inbox(activity) == problems


def test_lemmy_has_no_use_for_a_reject(app, world, sent):
    """A known limit, harmless: Lemmy 0.19 takes no Reject, and treats an unanswered Follow as pending."""
    _follow_from_a_banned_lemmy_user(world)
    reject = [body for body in _to_lemmy(sent) if body['type'] == 'Reject']
    assert len(reject) == 1
    assert lemmy_inbox(reject[0])[0].startswith('$: matches no variant of AnnouncableActivities')


def test_lemmy_has_no_use_for_a_persons_boost(app, world, sent):
    """A known limit, harmless: Lemmy 0.19 takes an Announce only from a community. Mastodon and others read a
    member's boost.
    """
    _boost(world)
    announce, undo = _to_lemmy(sent)
    assert lemmy_inbox(announce) == [
        '$: matches no variant of AnnouncableActivities; closest, Vote: $.type: "Announce" is not one of '
        "['Like', 'Dislike'] (VoteType)"]
    assert check(announce, 'AnnounceActivity', contract('lemmy'), resolve=resolve)[0] == [
        f'$.actor: {SERVER}/u/alice is a Person, not a Group (ApubCommunity)']
    assert lemmy_inbox(undo)


@pytest.mark.parametrize('url, path, kind', [
    (f'{SERVER}/u/alice', '$.actor', 'Person'), (f'{SERVER}/c/books', '$.object', 'Group'),
    (f'{SERVER}/c/books/followers', '$.object', None), (f'{SERVER}/post/1', '$.object.inReplyTo', 'Page'),
    (f'{SERVER}/', '$.object', 'Instance'), (f'{SERVER}/actor', '$.actor', 'Instance'),
    (f'https://{LEMMY}/users/bob', '$.object.attributedTo', 'Person'), ('https://elsewhere.example/u/x', '$.actor', None),
    (f'{SERVER}/u/alice', '$.to[0]', None)])
def test_resolve_names_what_lemmy_would_fetch(url, path, kind):
    assert resolve(url, path) == kind
