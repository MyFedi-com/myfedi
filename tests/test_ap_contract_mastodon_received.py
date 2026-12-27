"""What a Mastodon server sends us: Mastodon 5.0.1's activities, recorded by interop/capture_peer_activities.py,
go through our inbox in the order it sent them (tests/ap_recorded_replay.py).

`bob` follows, replies, likes, boosts, mentions, messages, posts, reports and blocks alice, a local member.
Each step must log what `OUTCOMES` gives and have its effect (`EFFECTS`). Bob is made a month old, because
our anti-spam limits refuse some of what a new account sends.
"""
import pytest
import respx

from app import db
from app.activitypub.util import find_microblogging_community
from app.models import ChatMessage, CommunityMember, Post, PostBoost, PostReply, PostVote, Report, UserBlock, \
    UserFollower, UserFollowRequest
from tests.ap_recorded_replay import PeerServer, deliver, embedded_objects, holds, local_posts, peer_instance, \
    recorded, remote_actor, steps, stub_lock
from tests.factories import make_post, make_user
from tests.test_actor_profiles import seed_actors

RECORDING = recorded('mastodon-5.0.1.recorded.json')
BOB = next(actor['id'] for actor in RECORDING['actors'] if actor['type'] == 'Person')   # bob, as recorded
STATUSES = f'{BOB}/statuses'


@pytest.fixture
def world(app, db_session, monkeypatch, redis_double):
    """alice, bob and alice's posts as the recording needs them, with bob's server answering our fetches."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    stub_lock(monkeypatch, redis_double)
    seed_actors()
    alice = make_user(None, 'alice', local=True, with_keys=True)
    alice.ap_profile_id = alice.ap_public_url = 'https://test.piefed.local/u/alice'
    microblogs = find_microblogging_community()
    posts = {url: make_post(microblogs, alice, url, title='a post of alice') for url in local_posts(RECORDING)}
    instance = peer_instance('mastodon.test', 'mastodon')
    actors = {document['id']: remote_actor(instance, document) for document in RECORDING['actors']
              if document['type'] == 'Person'}
    bob = actors[BOB]
    # alice follows bob, as in the harness, until he removes her
    db.session.add(UserFollower(local_user_id=alice.id, remote_user_id=bob.id, is_inward=False, is_accepted=True))
    db.session.add(UserFollowRequest(user_id=alice.id, follow_id=bob.id))  # kept after his Accept, as PieFed does
    db.session.commit()
    server = PeerServer(embedded_objects(RECORDING))
    with respx.mock(assert_all_called=False) as router:
        router.route(host='mastodon.test').mock(side_effect=server.answer)
        yield {'alice': alice, 'bob': bob, 'microblogs': microblogs, 'post': next(iter(posts.values())),
               'server': server}


def _post(url):
    return Post.query.filter_by(ap_id=url).one_or_none()


def _reply(url):
    return PostReply.query.filter_by(ap_id=url).one_or_none()


def _follows_alice(w):
    return UserFollower.query.filter_by(local_user_id=w['alice'].id, remote_user_id=w['bob'].id,
                                        is_inward=True).count() == 1


def _member(w):
    return CommunityMember.query.filter_by(user_id=w['bob'].id, community_id=w['microblogs'].id).count() == 1


def _vote(w):
    vote = PostVote.query.filter_by(user_id=w['bob'].id, post_id=w['post'].id).one_or_none()
    return vote and vote.effect


def _created(document):
    return document['object']['id']


REPLY = RECORDING['steps']['CreateNoteReply'][0]['document']['object']['id']
MENTION = RECORDING['steps']['CreateNoteMention'][0]['document']['object']['id']
EFFECTS = {
    'FollowPerson': lambda w, d: _follows_alice(w),
    'UndoFollowPerson': lambda w, d: not _follows_alice(w),
    'FollowGroup': lambda w, d: _follows_alice(w) and _member(w),   # the harness's re-follow of alice, then the group
    'UndoFollowGroup': lambda w, d: not _member(w),
    'CreateNoteReply': lambda w, d: _reply(REPLY) is not None and _reply(REPLY).post_id == w['post'].id,
    'UpdateNoteReply': lambda w, d: 'edited reply' in _reply(REPLY).body,
    'LikePost': lambda w, d: _vote(w) == 1,
    'UndoLikePost': lambda w, d: _vote(w) is None,
    'AnnouncePost': lambda w, d: PostBoost.query.filter_by(user_id=w['bob'].id, post_id=w['post'].id).count() == 1,
    'UndoAnnouncePost': lambda w, d: PostBoost.query.filter_by(user_id=w['bob'].id).count() == 0,
    'DeleteNoteReply': lambda w, d: _reply(REPLY).deleted,
    'CreateNoteMention': lambda w, d: _post(MENTION) is not None,
    'CreateNoteDirect': lambda w, d: ChatMessage.query.filter_by(sender_id=w['bob'].id,
                                                                 recipient_id=w['alice'].id).count() == 1,
    'CreateQuestion': lambda w, d: _post(_created(d[0])) is not None and _post(_created(d[0])).type == 5,
    'CreateNotePublic': lambda w, d: _post(_created(d[0])) is not None,
    'UpdatePerson': lambda w, d: 'Profile' in (w['bob'].about_html or w['bob'].about or ''),
    'RejectFollow': lambda w, d: UserFollower.query.filter_by(remote_user_id=w['bob'].id, is_inward=False,
                                                              is_accepted=True).count() == 0,
    'Flag': lambda w, d: Report.query.filter_by(suspect_post_id=w['post'].id).count() == 1,
    'BlockPerson': lambda w, d: not _follows_alice(w) and UserBlock.query.filter_by(
        blocker_id=w['bob'].id, blocked_id=w['alice'].id).count() == 1,
    'UndoBlockPerson': lambda w, d: UserBlock.query.count() == 0,
    'DeleteNoteMention': lambda w, d: _post(MENTION).deleted,
}

SUCCESS = [('success', None)]
# step -> what each of its documents logs; a step not listed logs one plain success per document
OUTCOMES = {
    'FollowGroup': SUCCESS * 2,
    'BlockPerson': SUCCESS * 2,
}


def test_every_step_has_an_effect_to_check():
    assert [name for name, _entries in steps(RECORDING)] == list(EFFECTS)
    assert all(entries for _name, entries in steps(RECORDING)), 'a step the harness never got'


def test_we_act_on_what_mastodon_sends(world):
    found = []
    for name, entries in steps(RECORDING):
        documents = [entry['document'] for entry in entries]
        logged = [row for document in documents for row in deliver(document)]
        found.append((name, logged, holds(EFFECTS[name], world, documents)))
    expected = [(name, OUTCOMES.get(name, SUCCESS * len(entries)), True) for name, entries in steps(RECORDING)]
    assert found == expected
