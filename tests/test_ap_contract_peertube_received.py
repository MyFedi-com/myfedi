"""What a PeerTube 9.0.0 server sends us: its recorded activities (interop/capture_peer_activities.py) go through our
inbox in the order it sent them (tests/ap_recorded_replay.py), and each step has the log rows and the effect given here.

`carol` subscribes to alice's video channel `vc_media`, votes and comments on alice's video, undoes it all and
unsubscribes. Then, followed by alice, her own channel uploads, edits and deletes a video.

The shared inbox drops every activity of PeerTube's instance actor (`accounts/peertube`, which Announces each new video)
before it is processed, so the replay does not process them either.
"""
import pytest
import respx

from app import db
from app.models import CommunityJoinRequest, CommunityMember, Post, PostReply, PostVote
from tests.ap_recorded_replay import PeerServer, deliver, embedded_objects, holds, local_posts, peer_instance, \
    recorded, remote_actor, steps, stub_lock
from tests.factories import make_community, make_post, make_user
from tests.test_actor_profiles import seed_actors

RECORDING = recorded('peertube-9.0.0.recorded.json')
PT = 'https://peertube.test'
CAROL = f'{PT}/accounts/carol'
CHANNEL = f'{PT}/video-channels/carol_channel'
INSTANCE_ACTOR = f'{PT}/accounts/peertube'
# as recorded: carol's video, her comment on our post, her comment on her own video
VIDEO = RECORDING['steps']['UpdateVideo'][0]['document']['object']['id']
COMMENT = RECORDING['steps']['CreateNoteComment'][0]['document']['object']['id']
OWN_COMMENT = RECORDING['steps']['CreateNoteOwnVideo'][0]['document']['object']['id']


@pytest.fixture
def world(app, db_session, monkeypatch, redis_double):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    stub_lock(monkeypatch, redis_double)
    seed_actors()
    alice = make_user(None, 'alice', local=True, with_keys=True)
    alice.ap_profile_id = alice.ap_public_url = 'https://test.piefed.local/u/alice'
    vc_media = make_community('vc_media', kind='video_channel')
    posts = [make_post(vc_media, alice, url, title='a video of alice') for url in local_posts(RECORDING)]
    instance = peer_instance('peertube.test', 'peertube')
    actors = {document['id']: document for document in RECORDING['actors']}
    carol = remote_actor(instance, actors[CAROL])
    channel = make_community(name='carol_channel', host='peertube.test')
    group = actors[CHANNEL]
    channel.instance_id, channel.ap_id, channel.ap_inbox_url = instance.id, 'carol_channel@peertube.test', group['inbox']
    channel.ap_profile_id, channel.ap_public_url = CHANNEL.lower(), CHANNEL
    channel.ap_followers_url, channel.ap_fetched_at = group['followers'], carol.ap_fetched_at
    db.session.flush()
    db.session.add(CommunityJoinRequest(user_id=alice.id, community_id=channel.id))   # answered by the Accept
    db.session.commit()
    server = PeerServer(embedded_objects(RECORDING))
    with respx.mock(assert_all_called=False) as router:
        router.route(host='peertube.test').mock(side_effect=server.answer)
        yield {'alice': alice, 'carol': carol, 'vc_media': vc_media, 'channel': channel, 'video_post': posts[0],
               'server': server}


def _vote(w):
    vote = PostVote.query.filter_by(user_id=w['carol'].id, post_id=w['video_post'].id).one_or_none()
    return vote and vote.effect


def _member(user, community):
    return CommunityMember.query.filter_by(user_id=user.id, community_id=community.id).count() == 1


def _post(url):
    return Post.query.filter_by(ap_id=url).one_or_none()


def _reply(url):
    return PostReply.query.filter_by(ap_id=url).one_or_none()


EFFECTS = {
    'FollowGroup': lambda w, d: _member(w['carol'], w['vc_media']),
    'LikeVideo': lambda w, d: _vote(w) == 1,
    'DislikeVideo': lambda w, d: _vote(w) == -1,   # its Dislike, then the Undo of the Like it replaces
    'UndoDislikeVideo': lambda w, d: _vote(w) is None,
    'CreateNoteComment': lambda w, d: _reply(COMMENT).post_id == w['video_post'].id,
    'DeleteNoteComment': lambda w, d: _reply(COMMENT).deleted,
    'UndoFollowGroup': lambda w, d: not _member(w['carol'], w['vc_media']),
    'CreateVideo': lambda w, d: _member(w['alice'], w['channel']) and _post(VIDEO).community_id == w['channel'].id,
    'UpdateVideo': lambda w, d: 'renamed' in _post(VIDEO).title,
    'CreateNoteOwnVideo': lambda w, d: _reply(OWN_COMMENT).post_id == _post(VIDEO).id,
    'UpdateGroup': lambda w, d: 'Channel' in (w['channel'].description or ''),
    'UpdatePerson': lambda w, d: 'Account' in (w['carol'].about or ''),
    'DeleteVideo': lambda w, d: _post(VIDEO).deleted,
}

SUCCESS = [('success', None)]
DROPPED = [('ignored', 'dropped at the shared inbox: an activity of the instance actor')]
OUTCOMES = {
    # The Undo of the Like that the Dislike replaces must not take the dislike away.
    'DislikeVideo': SUCCESS + [('ignored', 'Undo Like: the vote held is the other way')],
    'CreateVideo': SUCCESS + DROPPED + SUCCESS * 2,   # the channel's Accept, the instance actor's Announce, then its own
}


def _deliver(document):
    if document['actor'] == INSTANCE_ACTOR:   # the shared inbox's rule (module docstring)
        assert document['actor'].endswith('accounts/peertube')
        return DROPPED
    return deliver(document)


def test_every_step_has_an_effect_to_check():
    assert [name for name, _entries in steps(RECORDING)] == list(EFFECTS)
    assert all(entries for _name, entries in steps(RECORDING)), 'a step the harness never got'


def test_we_act_on_what_peertube_sends(world):
    found = []
    for name, entries in steps(RECORDING):
        documents = [entry['document'] for entry in entries]
        logged = [row for document in documents for row in _deliver(document)]
        db.session.expire_all()
        found.append((name, logged, holds(EFFECTS[name], world, documents)))
    expected = [(name, OUTCOMES.get(name, SUCCESS * len(entries)), True) for name, entries in steps(RECORDING)]
    assert found == expected
