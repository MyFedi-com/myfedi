"""From a PeerTube server an Undo of a Like takes back only a like, and an Undo of a Dislike only a dislike.

PeerTube changes a rating by sending the new one first and then the Undo of the old one: a like turned dislike arrives
as Dislike, then Undo Like. The late Undo must leave the vote the person holds now, and is logged as ignored.

Lemmy names every vote it undoes a Like, a dislike too (tests/test_ap_contract_lemmy_received.py), so from any other
server an Undo takes back the vote held.
"""
import pytest

from app import db
from app.models import ActivityPubLog, PostReplyVote, PostVote
from tests.factories import make_post_reply_vote, make_post_vote
import tests.test_ap_interop_undo_emoji_react as emoji_react
from tests.test_inbox_dispatch_preamble import dispatch
from tests.test_inbox_dispatch_undo_content import undo_activity

scene = emoji_react.scene   # a remote post and reply, and a remote voter


def _held(scene, target):
    if target == 'post':
        vote = PostVote.query.filter_by(user_id=scene.voter.id, post_id=scene.post.id).one_or_none()
    else:
        vote = PostReplyVote.query.filter_by(user_id=scene.voter.id, post_reply_id=scene.reply.id).one_or_none()
    return vote and vote.effect


def _software(scene, software):
    scene.voter.instance.software = software
    db.session.commit()


@pytest.mark.parametrize('target', ['post', 'reply'])
@pytest.mark.parametrize('undone, held', [('Like', -1.0), ('Dislike', 1.0)])
def test_from_peertube_an_undo_of_one_direction_leaves_a_vote_the_other_way(scene, target, undone, held):
    _software(scene, 'peertube')
    voted_on = getattr(scene, target)
    (make_post_vote if target == 'post' else make_post_reply_vote)(scene.voter, voted_on, held)

    dispatch(undo_activity(scene.voter, undone, voted_on.ap_id))

    assert _held(scene, target) == held
    log = ActivityPubLog.query.one()
    assert (log.activity_type, log.result, log.exception_message) == (
        'Undo Vote', 'ignored', f'Undo {undone}: the vote held is the other way')
    assert scene.relayed == []


@pytest.mark.parametrize('software', ['peertube', 'lemmy'])
@pytest.mark.parametrize('target', ['post', 'reply'])
@pytest.mark.parametrize('undone, held', [('Like', 1.0), ('Dislike', -1.0)])
def test_an_undo_of_the_vote_held_takes_it_back(scene, software, target, undone, held):
    _software(scene, software)
    voted_on = getattr(scene, target)
    (make_post_vote if target == 'post' else make_post_reply_vote)(scene.voter, voted_on, held)

    dispatch(undo_activity(scene.voter, undone, voted_on.ap_id))

    assert _held(scene, target) is None
    assert ActivityPubLog.query.one().result == 'success'


@pytest.mark.parametrize('software', ['lemmy', 'mbin', None])
@pytest.mark.parametrize('target', ['post', 'reply'])
@pytest.mark.parametrize('undone, held', [('Like', -1.0), ('Dislike', 1.0)])
def test_from_other_servers_an_undo_takes_back_the_vote_whichever_way(scene, software, target, undone, held):
    _software(scene, software)
    voted_on = getattr(scene, target)
    (make_post_vote if target == 'post' else make_post_reply_vote)(scene.voter, voted_on, held)

    dispatch(undo_activity(scene.voter, undone, voted_on.ap_id))

    assert _held(scene, target) is None
    assert ActivityPubLog.query.one().result == 'success'
