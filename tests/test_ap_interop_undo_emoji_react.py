"""An Undo of an EmojiReact takes the reaction back, and every undo of a vote that carried an emoji rebuilds the
emoji_reactions cache.

An inbound EmojiReact is a vote row with an emoji, one per user and target. `undo_reaction` takes that row back only
when it carries an emoji (a plain Like is not a reaction) and only when it still carries the emoji being undone: a user
who has switched to another reaction keeps the new one. An Undo that names no emoji takes back whichever it holds.
"""
from types import SimpleNamespace

import pytest

from app import db
from app.models import ActivityPubLog, Post, PostReply, PostReplyVote, PostVote
from tests.factories import (make_community, make_post, make_post_reply, make_post_reply_vote,
                             make_post_vote, resolvable_remote_author, seed_community_owner)
from tests.test_inbox_dispatch_lock_delete import record_moderation
from tests.test_inbox_dispatch_preamble import dispatch
from tests.test_inbox_dispatch_undo_content import undo_activity

PEER = 'peer.example'


@pytest.fixture
def scene(app, db_session, monkeypatch):
    """A remote community with a post and a reply, and two remote voters.

    The voters come from `resolvable_remote_author`, so the dispatcher's actor lookup only reads the database.
    `announce_activity_to_followers` is recorded, not run.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    calls = record_moderation(monkeypatch, 'announce_activity_to_followers')
    instance = seed_community_owner(PEER)
    author = resolvable_remote_author(instance, 'author')
    voter = resolvable_remote_author(instance, 'voter')
    other = resolvable_remote_author(instance, 'other')
    community = make_community(host=PEER)
    post = make_post(community, author, f'https://{PEER}/post/1')
    reply = make_post_reply(post, author)
    reply.ap_id = f'https://{PEER}/comment/1'
    db.session.commit()
    return SimpleNamespace(voter=voter, other=other, post=post, reply=reply,
                           relayed=calls['announce_activity_to_followers'])


def react(user, target, emoji, effect=1.0):
    """Leave the state `Post.vote(user, 'upvote', emoji)` does: one vote row carrying the emoji, the counters moved
    and the cache rebuilt. A negative `effect` gives a downvote carrying an emoji.
    """
    if isinstance(target, Post):
        vote = make_post_vote(user, target, effect)
    else:
        vote = make_post_reply_vote(user, target, effect)
    vote.emoji = emoji
    if effect < 0:
        target.down_votes += 1
    else:
        target.up_votes += 1
    target.score += effect
    db.session.commit()
    target.update_reaction_cache()
    db.session.commit()


def tokens(model, target_id):
    db.session.expire_all()
    reactions = db.session.get(model, target_id).emoji_reactions
    return None if reactions is None else [reaction['token'] for reaction in reactions]


def test_an_undo_of_an_emoji_react_on_a_post_takes_the_reaction_back(scene):
    react(scene.voter, scene.post, '🎉')
    react(scene.other, scene.post, '👍')

    dispatch(undo_activity(scene.voter, 'EmojiReact', scene.post.ap_id, content='🎉'))

    assert PostVote.query.filter_by(user_id=scene.voter.id, post_id=scene.post.id).count() == 0
    assert tokens(Post, scene.post.id) == ['👍']
    assert db.session.get(Post, scene.post.id).up_votes == 1
    log = ActivityPubLog.query.one()
    assert (log.activity_type, log.result) == ('Undo Vote', 'success')
    assert len(scene.relayed) == 1


def test_an_undo_of_an_emoji_react_on_a_reply_takes_the_reaction_back(scene):
    react(scene.voter, scene.reply, '🎉')

    dispatch(undo_activity(scene.voter, 'EmojiReact', scene.reply.ap_id, content='🎉'))

    assert PostReplyVote.query.filter_by(user_id=scene.voter.id, post_reply_id=scene.reply.id).count() == 0
    assert tokens(PostReply, scene.reply.id) == []


def test_an_undo_naming_another_emoji_keeps_the_current_reaction(scene):
    """The voter has switched from 🎉 to 👍 since; the late Undo of the 🎉 must not take
    the 👍 away."""
    react(scene.voter, scene.post, '👍')

    dispatch(undo_activity(scene.voter, 'EmojiReact', scene.post.ap_id, content='🎉'))

    assert PostVote.query.filter_by(user_id=scene.voter.id, post_id=scene.post.id).count() == 1
    assert tokens(Post, scene.post.id) == ['👍']
    assert ActivityPubLog.query.one().result == 'ignored'
    assert scene.relayed == []


@pytest.mark.parametrize('content', [{'content': '🎉'}, {}])
def test_an_undo_of_an_emoji_react_never_takes_back_a_plain_vote(scene, content):
    make_post_vote(scene.voter, scene.post, 1.0)

    dispatch(undo_activity(scene.voter, 'EmojiReact', scene.post.ap_id, **content))

    assert PostVote.query.filter_by(user_id=scene.voter.id, post_id=scene.post.id).count() == 1
    log = ActivityPubLog.query.one()
    assert (log.activity_type, log.result) == ('Undo Vote', 'ignored')
    assert log.exception_message == 'Undo EmojiReact: no reaction to take back'
    assert scene.relayed == []


def test_an_undo_of_an_emoji_react_on_a_downvote_carrying_it_takes_the_downvote_back(scene):
    react(scene.voter, scene.post, '😡', effect=-1.0)

    dispatch(undo_activity(scene.voter, 'EmojiReact', scene.post.ap_id, content='😡'))

    assert PostVote.query.filter_by(user_id=scene.voter.id, post_id=scene.post.id).count() == 0
    db.session.expire_all()
    post = db.session.get(Post, scene.post.id)
    assert (post.down_votes, post.score) == (0, 0)
    assert tokens(Post, scene.post.id) == []


def test_an_undo_of_an_emoji_react_without_content_takes_the_vote_back(scene):
    """No emoji named, nothing to compare: the user's vote on the target is the reaction."""
    react(scene.voter, scene.post, '🎉')

    dispatch(undo_activity(scene.voter, 'EmojiReact', scene.post.ap_id))

    assert PostVote.query.filter_by(user_id=scene.voter.id, post_id=scene.post.id).count() == 0
    assert tokens(Post, scene.post.id) == []


def test_an_undo_like_of_a_vote_with_an_emoji_rebuilds_the_cache(scene):
    react(scene.voter, scene.post, '🎉')
    react(scene.other, scene.post, '👍')

    dispatch(undo_activity(scene.voter, 'Like', scene.post.ap_id))

    assert tokens(Post, scene.post.id) == ['👍']


def test_an_undo_like_of_a_vote_with_an_emoji_on_a_reply_rebuilds_the_cache(scene):
    react(scene.voter, scene.reply, '🎉')

    dispatch(undo_activity(scene.voter, 'Like', scene.reply.ap_id))

    assert tokens(PostReply, scene.reply.id) == []


def test_an_undo_like_of_a_plain_vote_leaves_the_cache_alone(scene):
    """A vote with no emoji never touched the cache, so a post nobody reacted to keeps `emoji_reactions` None rather
    than gaining [].
    """
    make_post_vote(scene.voter, scene.post, 1.0)

    dispatch(undo_activity(scene.voter, 'Like', scene.post.ap_id))

    assert PostVote.query.filter_by(user_id=scene.voter.id, post_id=scene.post.id).count() == 0
    assert tokens(Post, scene.post.id) is None


def test_an_undo_of_an_emoji_react_with_no_vote_at_all_changes_nothing(scene):
    dispatch(undo_activity(scene.voter, 'EmojiReact', scene.post.ap_id, content='🎉'))

    log = ActivityPubLog.query.one()
    assert (log.result, log.exception_message) == ('ignored', 'Undo EmojiReact: no reaction to take back')
    assert scene.relayed == []


def test_an_undo_of_an_emoji_react_on_an_unknown_target_is_a_failure(scene):
    dispatch(undo_activity(scene.voter, 'EmojiReact', f'https://{PEER}/post/404', content='🎉'))

    log = ActivityPubLog.query.one()
    assert (log.result, log.exception_message) == ('failure', f'Unfound object https://{PEER}/post/404')
