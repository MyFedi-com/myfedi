"""Every activity we deliver to a PeerTube 9.0.0 server is one it acts on, or one whose refusal is listed here
(`NOT_TAKEN`, `COMMENT_VOTE`, `PRIVATE_MESSAGE`). Each is sent by the code that sends it in use, and checked by
PeerTube's routing and rules (tests/peertube_inbox.py) against what that server holds: bob, his channel and its video,
and what it fetched of ours.
"""
import pytest

from app.models import PostReply
from tests.ap_peer_world import author_of, fetcher, signed
from tests.peertube_inbox import PeerTube, peertube_inbox, peertube_reads
from tests.test_ap_contract_lemmy_sent import _alices_post, _boost, _follow_from_lemmy, \
    _membership, _person_follow, _private_message, _profile_update, _reply_edit_delete_restore, \
    _reports, _votes, peer_world
from tests import test_ap_contract_lemmy_sent as lemmy_sent

PEERTUBE = 'peertube.example'
sent = lemmy_sent.sent   # the fixture capturing every signed delivery


@pytest.fixture
def world(app, db_session):
    return peer_world(app, PEERTUBE, 'peertube', 'bobs_channel', '/featured', '/moderators')


def receiver(app, world, inbox: str) -> PeerTube:
    """The PeerTube server bob is on, as it stands once the scenario has run: bob's channel and its video, a
    comment on it, and what it fetches of ours."""
    kinds = {world.bob.ap_profile_id: 'Person', world.remote.public_url(): 'Group', world.bobs_post.ap_id: 'Video',
             f'https://{PEERTUBE}/comment/1': 'Comment'}
    for reply in PostReply.query.filter(PostReply.ap_id.like(f'{lemmy_sent.SERVER}/%')):
        kinds[reply.ap_id] = 'Comment'   # a comment of ours PeerTube took
    fetch = fetcher(app)

    def kind(url):
        if url in kinds:
            return kinds[url]
        document = fetch(url)
        return document.get('type') if document else None
    # bob sent the Follow that an Accept or Reject of ours answers.
    return PeerTube(PEERTUBE, kind, author_of, fetch, personal=inbox != world.peer.inbox,
                    follower=world.bob.ap_profile_id)


U = 'Undo'
# scenario -> (what drives it, the (type, the type of its object) of each delivery to PeerTube, in order)
SCENARIOS = {
    'votes on a PeerTube video and a comment': (_votes, [
        ('Like', None), ('Dislike', None), (U, 'Like'), ('Like', None), (U, 'Like')]),
    'a comment on a PeerTube video, edited, deleted and restored': (
        lambda w: _reply_edit_delete_restore(w, w.bobs_post),
        [('Create', 'Note'), ('Update', 'Note'), ('Delete', 'Tombstone'), (U, 'Delete')]),
    'a report of a PeerTube video': (_reports, [('Flag', None)]),
    'joining and leaving a PeerTube channel': (lambda w: _membership(w, w.app), [('Follow', None), (U, 'Follow')]),
    'following and unfollowing a PeerTube account': (_person_follow, [('Follow', None), (U, 'Follow')]),
    'a private message to a PeerTube account, deleted and restored': (_private_message, [
        ('Create', 'Note'), ('Delete', 'Tombstone'), (U, 'Delete')]),
    'a PeerTube account follows alice: Accept': (lambda w: _follow_from_lemmy(w, w.alice), [('Accept', 'Follow')]),
    'a profile update': (_profile_update, [('Update', 'Person')]),
    'a boost of a PeerTube video, and its undoing': (_boost, [('Announce', None), (U, 'Announce')]),
}

# (the delivery's type, its object's type) -> why PeerTube has no use for it. Known limits, kept.
NOT_TAKEN = {
    # No comment edits: PeerTube takes an Update of an actor, a video, a playlist or a cache file only.
    ('Update', 'Note'): ('matches no variant of UpdatedObject',),
    # No Undo of a Delete: a restored comment stays deleted on PeerTube.
    (U, 'Delete'): ('takes no Undo of Delete',),
    # PeerTube takes an Announce from a channel or an instance only, not from a person.
    ('Announce', None): ('takes no Announce from a Person',),
}
# A vote on a comment: PeerTube rates videos only.
COMMENT_VOTE = ('no video here',)
# PeerTube has no private messages, and a Note in reply to no video is no comment.
PRIVATE_MESSAGE = ('matches no variant of CreatedObject', 'inReplyTo', 'neither public nor unlisted', 'holds no such',
                   'takes no Undo of Delete')


def _expected_refusals(scenario: str, body: dict):
    key = (body['type'], body['object'].get('type') if isinstance(body['object'], dict) else None)
    if scenario.startswith('a private message'):
        return PRIVATE_MESSAGE
    if scenario.startswith('votes') and f'https://{PEERTUBE}/comment/1' in str(body['object']):
        return COMMENT_VOTE
    return NOT_TAKEN.get(key)


@pytest.mark.parametrize('scenario', SCENARIOS)
def test_peertube_can_act_on_what_we_send(app, world, sent, scenario):
    drive, expected_sequence = SCENARIOS[scenario]
    drive(world)
    deliveries = signed(sent, PEERTUBE)
    assert [(body['type'], body['object'].get('type') if isinstance(body['object'], dict) else None)
            for _, body, _ in deliveries] == expected_sequence
    for inbox, body, signer in deliveries:   # the Undo of a share PeerTube never made finds none: harmless
        problems = peertube_inbox(body, receiver(app, world, inbox), signer)
        expected = _expected_refusals(scenario, body)
        if expected is not None:
            assert problems and all(any(reason in problem for reason in expected) for problem in problems), \
                (problems, body)
        else:
            assert problems == [], f'PeerTube 9.0.0 cannot act on our {body["type"]}: {problems}\n{body}'


@pytest.mark.parametrize('scenario', SCENARIOS)
def test_peertube_can_read_each_signer(app, world, sent, scenario):
    """PeerTube fetches the signing actor to verify the signature, and creates it."""
    SCENARIOS[scenario][0](world)
    fetch = fetcher(app)
    server = PeerTube(PEERTUBE, fetch=fetch)
    for signer in {signer for _, _, signer in signed(sent, PEERTUBE)}:
        assert peertube_reads(fetch(signer), 'Actor', server, signer) == [], signer


def test_a_report_says_why(app, world, sent):
    """PeerTube refuses a report without a reason of 2 to 3000 characters in `content`; it names the one video."""
    _reports(world)
    [(_, flag, _)] = signed(sent, PEERTUBE)
    assert (flag['object'], flag['content']) == (world.bobs_post.ap_id, 'spam')


def test_a_comment_on_our_post_is_no_comment_to_peertube(app, world, sent):
    """PeerTube walks a comment's thread to a video. Our post is a Page, so a comment under it is refused; it is
    sent only to servers where someone follows its author.
    """
    post = _alices_post(world, world.local)
    reply = lemmy_sent._alices_reply(world, post)
    note = fetcher(app)(reply.ap_id)
    create = {'id': f'{lemmy_sent.SERVER}/activities/create/1', 'type': 'Create', 'actor': world.alice.public_url(),
              'object': note, 'to': note['to']}
    fetch = fetcher(app)
    unseen = PeerTube(PEERTUBE, lambda url: (fetch(url) or {}).get('type'), author_of, fetch)
    assert any('neither a video nor a comment' in problem for problem in peertube_inbox(create, unseen))


def test_peertube_cannot_create_our_community(app, world):
    """PeerTube creates a Group only as a channel of a Person on its own host. Our community's attributedTo is
    its moderators collection, so no PeerTube account can follow it: a known limit, kept. A video channel
    names its owner and is created (test_video_channel_owner).
    """
    fetch = fetcher(app)
    community = world.local.public_url()
    assert peertube_reads(fetch(community), 'Actor', PeerTube(PEERTUBE, fetch=fetch), community) == [
        f"$.attributedTo: no Person of the Group's host among ['{community}/moderators']: "
        '"Cannot find account attributed to video channel" (actors/get.ts:197-200, 231-246, 265-276)']

