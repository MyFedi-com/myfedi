"""Votes arriving through the inbox: Like and EmojiReact, Dislike, PollVote (a vote in a poll) and ChooseAnswer (a reply
marked as the answer to a question).

The first tests show that the dispatcher hands each type to its own function. The rest call `process_upvote`,
`process_downvote`, `process_poll_vote` and `process_question_answer` directly, with a sender that is already resolved.

A refusal can have several causes, so each such test makes only one of them true.
"""
import contextlib

import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.activitypub.routes import process_downvote, process_poll_vote, process_question_answer, process_upvote
from app.constants import NOTIF_ANSWER
from app.models import (ActivityPubLog, BannedInstances, InstanceRole, Notification, Poll, PollChoice,
                        PollChoiceVote, PostReply, PostReplyVote, PostVote, utcnow)
from tests.factories import (inbox_activity, make_community, make_community_member, make_instance,
                             make_post, make_post_reply, make_site, make_user, make_user_block)
from tests.test_inbox_dispatch_preamble import dispatch


class _RedisLockOnlyDouble:
    """A Redis client whose lock does nothing, for `app.redis_client`. `redis_double` cannot serve here: its fakeredis
    has no Lua scripting, which redis-py needs to release a lock.
    """

    def lock(self, *args, **kwargs):
        return contextlib.nullcontext()

    def set(self, *args, **kwargs):  # mark_site_active: new content sets the site's ETag clock
        return True

    def get(self, *args, **kwargs):
        return None


@pytest.fixture
def redis_lock_only_double(monkeypatch):
    monkeypatch.setattr('app.redis_client', _RedisLockOnlyDouble())


def _seed_vote_scenario(host='peer.example'):
    """A voter and somebody else's post in a local community. Returns (voter, post).

    The instance and the first user are created before the community because `make_community` gives it instance 1 and
    owner 1. The community has no followers, so nothing is sent when a test does not double the announcement.
    """
    make_site()
    instance = make_instance(host)
    make_user(instance, 'community_owner')
    community = make_community(host=host)
    community.ap_fetched_at = utcnow()
    author = make_user(instance, 'author')
    voter = make_user(instance, 'voter')
    post = make_post(community, author, ap_id=f'https://{host}/objects/1')
    db.session.commit()
    return voter, post


@pytest.mark.parametrize('activity_type', ['Like', 'EmojiReact'])
def test_like_and_emojireact_dispatch_to_process_upvote(app, db_session, monkeypatch, activity_type):
    make_site()
    instance = make_instance('peer.example')
    actor = make_user(instance, 'alice')
    actor.ap_fetched_at = utcnow()
    db.session.commit()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_upvote',
                         lambda *args, **kwargs: calls.append(args))

    activity = inbox_activity(actor, activity_type=activity_type)

    dispatch(activity)

    assert len(calls) == 1
    user_arg, store_ap_json_arg, request_json_arg, announced_arg = calls[0]
    assert user_arg is not None and user_arg.id == actor.id
    assert store_ap_json_arg is True
    assert request_json_arg == activity
    assert announced_arg is False


def test_dislike_dispatches_to_process_downvote(app, db_session, monkeypatch):
    make_site()
    instance = make_instance('peer.example')
    actor = make_user(instance, 'alice')
    actor.ap_fetched_at = utcnow()
    db.session.commit()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_downvote',
                         lambda *args, **kwargs: calls.append(args))

    activity = inbox_activity(actor, activity_type='Dislike')

    dispatch(activity)

    assert len(calls) == 1
    user_arg, store_ap_json_arg, request_json_arg, announced_arg = calls[0]
    assert user_arg is not None and user_arg.id == actor.id
    assert store_ap_json_arg is True
    assert request_json_arg == activity
    assert announced_arg is False


@pytest.mark.parametrize('activity_type,delegate', [
    ('PollVote', 'process_poll_vote'),
    ('ChooseAnswer', 'process_question_answer'),
])
def test_poll_vote_and_choose_answer_dispatch_to_their_own_delegates(
        app, db_session, monkeypatch, activity_type, delegate):
    make_site()
    instance = make_instance('peer.example')
    actor = make_user(instance, 'alice')
    actor.ap_fetched_at = utcnow()
    db.session.commit()

    calls = []
    monkeypatch.setattr(activitypub_routes, delegate,
                        lambda *args, **kwargs: calls.append(args))

    activity = inbox_activity(actor, activity_type=activity_type)

    dispatch(activity)

    assert len(calls) == 1
    user_arg, store_ap_json_arg, request_json_arg, announced_arg = calls[0]
    assert user_arg is not None and user_arg.id == actor.id
    assert store_ap_json_arg is True
    assert request_json_arg == activity
    assert announced_arg is False


def test_upvote_of_an_unfound_object_logs_failure(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    voter, _post = _seed_vote_scenario()

    ap_id = 'https://peer.example/objects/does-not-exist'
    request_json = {'id': 'https://peer.example/activities/1', 'object': ap_id}

    process_upvote(voter, True, request_json, False)

    row = ActivityPubLog.query.one()
    assert row.result == 'failure'
    assert row.exception_message == f'Unfound object {ap_id}'
    assert PostVote.query.count() == 0


def test_upvote_success_votes_logs_and_announces_only_when_not_announced(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    voter, post = _seed_vote_scenario()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers',
                         lambda *args, **kwargs: calls.append((args, kwargs)))

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id}

    process_upvote(voter, True, request_json, False)

    vote = PostVote.query.filter_by(user_id=voter.id, post_id=post.id).one()
    assert vote.effect == 1
    assert ActivityPubLog.query.one().result == 'success'
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0].id == post.community_id
    assert args[1].id == voter.id
    assert args[2] is request_json
    assert kwargs == {'can_batch': True}


def test_upvote_announced_reads_the_nested_object_and_does_not_re_announce(app, db_session, monkeypatch):
    """The community that announced the vote has already sent it to its own followers."""
    voter, post = _seed_vote_scenario()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers',
                         lambda *args, **kwargs: calls.append((args, kwargs)))

    request_json = {
        'id': 'https://peer.example/activities/1',
        'object': {'object': post.ap_id},
    }

    process_upvote(voter, True, request_json, True, community=post.community)

    vote = PostVote.query.filter_by(user_id=voter.id, post_id=post.id).one()
    assert vote.effect == 1
    assert len(calls) == 0


def test_upvote_emoji_read_from_top_level_content_when_not_announced(app, db_session, monkeypatch):
    voter, post = _seed_vote_scenario()
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id,
                    'content': '\U0001F44D'}

    process_upvote(voter, True, request_json, False)

    vote = PostVote.query.filter_by(user_id=voter.id, post_id=post.id).one()
    assert vote.emoji == '\U0001F44D'


def test_upvote_emoji_read_from_nested_content_when_announced(app, db_session, monkeypatch):
    voter, post = _seed_vote_scenario()
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    request_json = {
        'id': 'https://peer.example/activities/1',
        'object': {'object': post.ap_id, 'content': '\U0001F389'},
    }

    process_upvote(voter, True, request_json, True, community=post.community)

    vote = PostVote.query.filter_by(user_id=voter.id, post_id=post.id).one()
    assert vote.emoji == '\U0001F389'


def test_upvote_unwraps_a_dict_object_with_an_id_key(app, db_session, monkeypatch):
    voter, post = _seed_vote_scenario()
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    request_json = {'id': 'https://peer.example/activities/1', 'object': {'id': post.ap_id}}

    process_upvote(voter, True, request_json, False)

    vote = PostVote.query.filter_by(user_id=voter.id, post_id=post.id).one()
    assert vote.effect == 1


def test_an_upvote_blocked_by_the_vote_quota_logs_ignored(app, db_session, monkeypatch):
    """A quota of -1 is already exceeded by a user who has not voted today."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setitem(app.config, 'VOTE_QUOTA', -1)
    voter, post = _seed_vote_scenario()

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id}

    process_upvote(voter, True, request_json, False)

    assert PostVote.query.count() == 0
    row = ActivityPubLog.query.one()
    assert row.result == 'ignored'
    assert row.exception_message == 'Cannot upvote this'


def test_a_downvote_blocked_by_the_vote_quota_logs_ignored(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setitem(app.config, 'VOTE_QUOTA', -1)
    voter, post = _seed_vote_scenario()

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id}

    process_downvote(voter, True, request_json, False)

    assert PostVote.query.count() == 0
    row = ActivityPubLog.query.one()
    assert row.result == 'ignored'
    assert row.exception_message == 'Cannot downvote this'


@pytest.mark.parametrize('process', [process_upvote, process_downvote])
def test_a_federated_vote_exactly_at_the_quota_is_refused(app, db_session, monkeypatch, process):
    """With a quota of 0, no vote at all may be cast. The local vote paths have the same limit."""
    monkeypatch.setitem(app.config, 'VOTE_QUOTA', 0)
    voter, post = _seed_vote_scenario()

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id}

    process(voter, True, request_json, False)

    assert PostVote.query.count() == 0


def test_upvote_blocked_by_a_bot_voter_via_can_upvote(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    voter, post = _seed_vote_scenario()
    voter.bot = True
    db.session.commit()

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id}

    process_upvote(voter, True, request_json, False)

    assert PostVote.query.count() == 0
    row = ActivityPubLog.query.one()
    assert row.result == 'ignored'
    assert row.exception_message == 'Cannot upvote this'


def test_upvote_blocked_by_a_banned_instance(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    voter, post = _seed_vote_scenario()
    db.session.add(BannedInstances(domain=voter.instance.domain))
    db.session.commit()

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id}

    process_upvote(voter, True, request_json, False)

    assert PostVote.query.count() == 0
    row = ActivityPubLog.query.one()
    assert row.result == 'ignored'
    assert row.exception_message == 'Cannot upvote this'


def test_upvote_blocked_by_the_authors_block_of_the_voter(app, db_session, monkeypatch):
    voter, post = _seed_vote_scenario()
    make_user_block(post.author, voter)

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id}

    process_upvote(voter, True, request_json, False)

    assert PostVote.query.count() == 0


def _seed_poll_scenario(host='peer.example'):
    """A voter and somebody else's post in a local community, with a single-choice poll that has one choice, 'yes'.
    Returns (voter, post, choice).
    """
    make_site()
    instance = make_instance(host)
    make_user(instance, 'community_owner')
    community = make_community(host=host)
    community.ap_fetched_at = utcnow()
    author = make_user(instance, 'author')
    voter = make_user(instance, 'voter')
    voter.ap_domain = host  # can_create_post_reply looks the voter's instance up by ap_domain
    post = make_post(community, author, ap_id=f'https://{host}/objects/1')
    poll = Poll(post_id=post.id, mode='single', local_only=False)
    db.session.add(poll)
    choice = PollChoice(post_id=post.id, choice_text='yes', sort_order=0)
    db.session.add(choice)
    db.session.commit()
    return voter, post, choice


def test_poll_vote_of_an_unfound_post_logs_failure(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    _voter, _post, _choice = _seed_poll_scenario()

    ap_id = 'https://peer.example/objects/does-not-exist'
    request_json = {'id': 'https://peer.example/activities/1', 'object': ap_id, 'choice_text': 'yes'}

    process_poll_vote(_voter, True, request_json, False)

    row = ActivityPubLog.query.one()
    assert row.result == 'failure'
    assert row.exception_message == f'Unfound object {ap_id}'
    assert PollChoiceVote.query.count() == 0


def test_poll_vote_success_votes_logs_and_announces_only_when_not_announced(app, db_session, monkeypatch):
    """Unlike a Like, a poll vote is not announced in a batch."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    voter, post, choice = _seed_poll_scenario()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers',
                         lambda *args, **kwargs: calls.append((args, kwargs)))

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id, 'choice_text': 'yes'}

    process_poll_vote(voter, True, request_json, False)

    vote = PollChoiceVote.query.filter_by(user_id=voter.id, choice_id=choice.id).one()
    assert vote.post_id == post.id
    assert db.session.get(PollChoice, choice.id).num_votes == 1
    assert ActivityPubLog.query.one().result == 'success'
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0].id == post.community_id
    assert args[1].id == voter.id
    assert args[2] is request_json
    assert kwargs == {}


def _vote(voter, post, choice_text, n):
    request_json = {'id': f'https://peer.example/activities/{n}', 'object': post.ap_id,
                    'choice_text': choice_text}
    process_poll_vote(voter, True, request_json, False)


def test_a_second_single_mode_poll_vote_replaces_the_first(app, db_session, monkeypatch):
    """Otherwise a remote voter could hold a vote on every choice of a single-choice poll."""
    voter, post, yes = _seed_poll_scenario()
    no = PollChoice(post_id=post.id, choice_text='no', sort_order=1)
    db.session.add(no)
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    _vote(voter, post, 'yes', 1)
    _vote(voter, post, 'no', 2)

    db.session.expire_all()
    assert [v.choice_id for v in PollChoiceVote.query.filter_by(user_id=voter.id)] == [no.id]
    assert db.session.get(PollChoice, yes.id).num_votes == 0
    assert db.session.get(PollChoice, no.id).num_votes == 1


def test_a_multiple_mode_poll_keeps_a_vote_per_choice(app, db_session, monkeypatch):
    voter, post, yes = _seed_poll_scenario()
    db.session.get(Poll, post.id).mode = 'multiple'
    no = PollChoice(post_id=post.id, choice_text='no', sort_order=1)
    db.session.add(no)
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    _vote(voter, post, 'yes', 1)
    _vote(voter, post, 'no', 2)

    db.session.expire_all()
    assert PollChoiceVote.query.filter_by(user_id=voter.id).count() == 2
    assert db.session.get(PollChoice, yes.id).num_votes == 1
    assert db.session.get(PollChoice, no.id).num_votes == 1


def test_poll_vote_announced_reads_the_nested_object_and_choice_text(app, db_session, monkeypatch):
    voter, post, choice = _seed_poll_scenario()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers',
                         lambda *args, **kwargs: calls.append((args, kwargs)))

    request_json = {
        'id': 'https://peer.example/activities/1',
        'object': {'object': post.ap_id, 'choice_text': 'yes'},
    }

    process_poll_vote(voter, True, request_json, True, community=post.community)

    vote = PollChoiceVote.query.filter_by(user_id=voter.id, choice_id=choice.id).one()
    assert vote.post_id == post.id
    assert len(calls) == 0


def test_poll_vote_unwraps_a_dict_object_with_an_id_key(app, db_session, monkeypatch):
    voter, post, choice = _seed_poll_scenario()
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    request_json = {'id': 'https://peer.example/activities/1', 'object': {'id': post.ap_id},
                    'choice_text': 'yes'}

    process_poll_vote(voter, True, request_json, False)

    vote = PollChoiceVote.query.filter_by(user_id=voter.id, choice_id=choice.id).one()
    assert vote.post_id == post.id


def test_poll_vote_of_an_unfound_choice_logs_failure(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    voter, post, _choice = _seed_poll_scenario()

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id,
                    'choice_text': 'does-not-exist'}

    process_poll_vote(voter, True, request_json, False)

    row = ActivityPubLog.query.one()
    assert row.result == 'failure'
    assert row.exception_message == 'Unfound poll choice does-not-exist'
    assert PollChoiceVote.query.count() == 0


def test_poll_vote_blocked_by_a_banned_instance(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    voter, post, _choice = _seed_poll_scenario()
    db.session.add(BannedInstances(domain=voter.instance.domain))
    db.session.commit()

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id, 'choice_text': 'yes'}

    process_poll_vote(voter, True, request_json, False)

    assert PollChoiceVote.query.count() == 0
    row = ActivityPubLog.query.one()
    assert row.result == 'ignored'
    assert row.exception_message == 'Cannot rate this'


def test_poll_vote_from_a_user_who_may_not_reply_is_refused(app, db_session, monkeypatch):
    """Voting in a poll needs the same permission as commenting on the post."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    voter, post, _choice = _seed_poll_scenario()
    voter.ban_comments = True
    db.session.commit()

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id, 'choice_text': 'yes'}

    process_poll_vote(voter, True, request_json, False)

    assert PollChoiceVote.query.count() == 0
    row = ActivityPubLog.query.one()
    assert row.result == 'failure'
    assert row.exception_message == 'Not allowed to vote in this poll'


def test_an_outsiders_poll_vote_in_a_private_community_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    voter, post, _choice = _seed_poll_scenario()
    post.community.private = True
    db.session.commit()

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id, 'choice_text': 'yes'}

    process_poll_vote(voter, True, request_json, False)

    assert PollChoiceVote.query.count() == 0
    assert ActivityPubLog.query.one().exception_message == 'Not allowed to vote in this poll'


def test_a_poll_vote_without_choice_text_is_refused(app, db_session, monkeypatch):
    """`choice_text` comes from the peer and may be missing."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    voter, post, _choice = _seed_poll_scenario()

    request_json = {'id': 'https://peer.example/activities/1', 'object': post.ap_id}

    process_poll_vote(voter, True, request_json, False)

    assert PollChoiceVote.query.count() == 0
    row = ActivityPubLog.query.one()
    assert row.result == 'failure'
    assert row.exception_message == 'Poll vote has no choice_text'


def _seed_qa_scenario(host='peer.example', same_author=False, local_reply_author=True, asks=False):
    """A user and a comment on a post in a local community. Returns (acting_user, reply).

    By default nothing lets the user choose the comment as the answer: post and comment have different authors, and
    nobody is a moderator or an admin. With `asks` the acting user wrote the post, which does allow it. With
    `same_author` somebody else wrote both, which does not.
    `local_reply_author` says whether the comment's author is ours, since only a local author is notified.
    """
    make_site()
    instance = make_instance(host)
    make_user(instance, 'community_owner')
    community = make_community(host=host)
    community.ap_fetched_at = utcnow()
    post_author = make_user(instance, 'post_author', local=(local_reply_author if same_author else False))
    reply_author = post_author if same_author else make_user(instance, 'reply_author', local=local_reply_author)
    acting_user = make_user(instance, 'acting_user')
    post = make_post(community, acting_user if asks else post_author, ap_id=f'https://{host}/objects/1')
    reply = make_post_reply(post, reply_author)
    reply.ap_id = f'https://{host}/objects/1/comment/1'
    db.session.commit()
    return acting_user, reply


def test_question_answer_of_an_unfound_reply_logs_failure(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    user, _reply = _seed_qa_scenario()

    ap_id = 'https://peer.example/objects/does-not-exist'
    request_json = {'id': 'https://peer.example/activities/1', 'object': ap_id}

    process_question_answer(user, True, request_json, False)

    row = ActivityPubLog.query.one()
    assert row.result == 'failure'
    assert row.exception_message == f'Unfound object {ap_id}'
    assert PostReply.query.one().answer is False


def test_question_answer_success_sets_answer_notifies_and_announces(app, db_session, monkeypatch, redis_lock_only_double):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    user, reply = _seed_qa_scenario(asks=True)

    calls = []
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers',
                         lambda *args, **kwargs: calls.append((args, kwargs)))

    request_json = {'id': 'https://peer.example/activities/1', 'object': reply.ap_id}

    process_question_answer(user, True, request_json, False)

    assert db.session.get(PostReply, reply.id).answer is True
    notif = Notification.query.one()
    assert notif.title == 'Answer was chosen'
    assert notif.user_id == reply.user_id
    assert notif.author_id == user.id
    assert notif.notif_type == NOTIF_ANSWER
    assert notif.subtype == 'answer_chosen'
    assert reply.author.unread_notifications == 1
    assert ActivityPubLog.query.one().result == 'success'
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0].id == reply.community_id
    assert args[1].id == user.id
    assert args[2] is request_json
    assert kwargs == {}


def test_question_answer_skips_notification_for_a_remote_reply_author(app, db_session, monkeypatch, redis_lock_only_double):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    user, reply = _seed_qa_scenario(asks=True, local_reply_author=False)
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    request_json = {'id': 'https://peer.example/activities/1', 'object': reply.ap_id}

    process_question_answer(user, True, request_json, False)

    assert db.session.get(PostReply, reply.id).answer is True
    assert Notification.query.count() == 0
    assert reply.author.unread_notifications == 0
    assert ActivityPubLog.query.one().result == 'success'


def test_question_answer_refused_by_default_logs_cannot_set_answer(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    user, reply = _seed_qa_scenario()

    request_json = {'id': 'https://peer.example/activities/1', 'object': reply.ap_id}

    process_question_answer(user, True, request_json, False)

    assert db.session.get(PostReply, reply.id).answer is False
    row = ActivityPubLog.query.one()
    assert row.result == 'ignored'
    assert row.exception_message == 'Cannot set answer'


def test_question_answer_refused_when_only_the_reply_author_asked_the_question(app, db_session, monkeypatch,
                                                                              redis_lock_only_double):
    """The comment and the post have the same author, but somebody else sent the activity."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    user, reply = _seed_qa_scenario(same_author=True)

    process_question_answer(user, True, {'id': 'https://peer.example/activities/1', 'object': reply.ap_id}, False)

    assert db.session.get(PostReply, reply.id).answer is False
    assert Notification.query.count() == 0
    assert ActivityPubLog.query.one().exception_message == 'Cannot set answer'


def test_question_answer_refused_for_the_replys_own_author(app, db_session, monkeypatch, redis_lock_only_double):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    _user, reply = _seed_qa_scenario()

    process_question_answer(reply.author, True, {'id': 'https://peer.example/activities/1', 'object': reply.ap_id},
                            False)

    assert db.session.get(PostReply, reply.id).answer is False
    assert ActivityPubLog.query.one().exception_message == 'Cannot set answer'


@pytest.mark.parametrize('announced', [False, True], ids=['direct', 'announced'])
def test_question_answer_granted_to_the_questions_author(app, db_session, monkeypatch, redis_lock_only_double,
                                                         announced):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    user, reply = _seed_qa_scenario(asks=True)
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)
    target = {'object': reply.ap_id} if announced else reply.ap_id

    process_question_answer(user, True, {'id': 'https://peer.example/activities/1', 'object': target}, announced,
                            community=reply.community if announced else None)

    assert db.session.get(PostReply, reply.id).answer is True
    assert ActivityPubLog.query.one().result == 'success'


@pytest.mark.parametrize('announcer', ['another community', 'no community'])
def test_question_answer_announced_by_another_community_is_refused(app, db_session, monkeypatch, redis_lock_only_double,
                                                                   announcer):
    """The actor inside an Announce is only the announcer's word, here the asker's name on another community's."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    user, reply = _seed_qa_scenario(asks=True)
    other = make_community('elsewhere', host='elsewhere.example') if announcer == 'another community' else None

    process_question_answer(user, True, {'id': 'https://elsewhere.example/activities/1',
                                         'object': {'object': reply.ap_id}}, True, community=other)

    assert db.session.get(PostReply, reply.id).answer is False
    assert Notification.query.count() == 0
    log = ActivityPubLog.query.one()
    assert (log.result, log.exception_message) == ('failure', 'Announced by a different community')


def test_question_answer_granted_to_a_moderator(app, db_session, monkeypatch, redis_lock_only_double):
    """The acting user moderates the community."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    user, reply = _seed_qa_scenario()
    make_community_member(user, reply.community, is_moderator=True)
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    request_json = {'id': 'https://peer.example/activities/1', 'object': reply.ap_id}

    process_question_answer(user, True, request_json, False)

    assert db.session.get(PostReply, reply.id).answer is True
    assert ActivityPubLog.query.one().result == 'success'


def test_question_answer_refused_when_only_the_reply_author_is_an_admin(app, db_session, monkeypatch,
                                                                       redis_lock_only_double):
    """The comment's author, not the acting user, is an admin of their own instance."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    user, reply = _seed_qa_scenario()
    db.session.add(InstanceRole(instance_id=reply.author.instance_id, user_id=reply.author.id, role='admin'))
    db.session.commit()

    process_question_answer(user, True, {'id': 'https://peer.example/activities/1', 'object': reply.ap_id}, False)

    assert db.session.get(PostReply, reply.id).answer is False
    assert ActivityPubLog.query.one().exception_message == 'Cannot set answer'


@pytest.mark.parametrize('of_the_community, chosen', [(True, True), (False, False)],
                         ids=["the community's server", 'another server'])
def test_question_answer_by_an_instance_admin(app, db_session, monkeypatch, redis_lock_only_double, of_the_community,
                                              chosen):
    """An admin of the community's own server is its staff; an admin of any other server is not."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    user, reply = _seed_qa_scenario()
    elsewhere = make_instance('elsewhere.example')
    reply.community.instance_id = user.instance_id if of_the_community else elsewhere.id
    db.session.add(InstanceRole(instance_id=user.instance_id, user_id=user.id, role='admin'))
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    process_question_answer(user, True, {'id': 'https://peer.example/activities/1', 'object': reply.ap_id}, False)

    assert db.session.get(PostReply, reply.id).answer is chosen
    assert ActivityPubLog.query.one().result == ('success' if chosen else 'ignored')


def test_question_answer_refused_for_a_banned_instance(app, db_session, monkeypatch):
    """The sender asked the question, which would be allowed if their instance were not banned."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    user, reply = _seed_qa_scenario(asks=True)
    db.session.add(BannedInstances(domain=user.instance.domain))
    db.session.commit()

    request_json = {'id': 'https://peer.example/activities/1', 'object': reply.ap_id}

    process_question_answer(user, True, request_json, False)

    assert db.session.get(PostReply, reply.id).answer is False
    row = ActivityPubLog.query.one()
    assert row.result == 'ignored'
    assert row.exception_message == 'Cannot set answer'


@pytest.mark.parametrize('process, effect', [(process_upvote, 1), (process_downvote, -1)])
@pytest.mark.parametrize('reply', [False, True], ids=['post', 'comment'])
def test_a_vote_already_cast_is_left_as_it_is(app, db_session, monkeypatch, redis_lock_only_double, process, effect,
                                              reply):
    """A Like says what the vote is, and only an Undo takes it back. The same vote can reach us twice (directly and
    announced, or retried), and must not be toggled off as a second click in the UI is.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *args, **kwargs: None)
    voter, post = _seed_vote_scenario()
    voted = make_post_reply(post, post.author, body='a comment') if reply else post
    voted.ap_id = 'https://peer.example/objects/2' if reply else voted.ap_id
    db.session.commit()

    for n in (1, 2):
        process(voter, True, {'id': f'https://peer.example/activities/{n}', 'object': voted.ap_id}, False)

    votes = (PostReplyVote.query.filter_by(user_id=voter.id, post_reply_id=voted.id) if reply else
             PostVote.query.filter_by(user_id=voter.id, post_id=voted.id)).all()
    assert [vote.effect for vote in votes] == [effect]
    db.session.refresh(voted)
    assert (voted.up_votes, voted.down_votes) == ((1, 0) if effect > 0 else (0, 1))
    assert [(row.result, row.exception_message) for row in ActivityPubLog.query.order_by(ActivityPubLog.id)] == [
        ('success', None), ('ignored', 'Vote already cast')]


def test_an_upvote_with_a_new_emoji_still_changes_the_emoji(app, db_session, monkeypatch, redis_lock_only_double):
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *args, **kwargs: None)
    voter, post = _seed_vote_scenario()
    process_upvote(voter, False, {'id': 'https://peer.example/activities/1', 'object': post.ap_id}, False)
    process_upvote(voter, False, {'id': 'https://peer.example/activities/2', 'object': post.ap_id,
                                  'content': '🎉'}, False)
    vote = PostVote.query.filter_by(user_id=voter.id, post_id=post.id).one()
    assert (vote.effect, vote.emoji) == (1, '🎉')


def test_only_a_like_that_changed_the_vote_is_marked_accepted(app, db_session, monkeypatch, redis_lock_only_double):
    """A second delivery of one Like, handled at the same time, can take the first one's vote back. Doubling `vote` to
    do nothing leaves the state such a race does: no vote of theirs, so nothing for an Undo to release."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *args, **kwargs: None)
    marked = []
    monkeypatch.setattr(activitypub_routes, 'mark_accepted', lambda activity, announced: marked.append(activity['id']))
    voter, post = _seed_vote_scenario()
    first, second = 'https://peer.example/activities/1', 'https://peer.example/activities/2'
    with monkeypatch.context() as patched:
        patched.setattr('app.models.Post.vote', lambda *args: None)
        process_upvote(voter, False, {'id': first, 'object': post.ap_id}, False)
    assert marked == []

    process_upvote(voter, False, {'id': second, 'object': post.ap_id}, False)
    assert marked == [second]
    assert [row.result for row in ActivityPubLog.query] == ['success', 'success']


def test_the_same_emoji_again_changes_nothing(app, db_session, monkeypatch, redis_lock_only_double):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *args, **kwargs: None)
    voter, post = _seed_vote_scenario()
    for n in (1, 2):
        process_upvote(voter, False, {'id': f'https://peer.example/activities/{n}', 'object': post.ap_id,
                                      'content': '🎉'}, False)
    vote = PostVote.query.filter_by(user_id=voter.id, post_id=post.id).one()
    assert (vote.effect, vote.emoji) == (1, '🎉')
    assert [row.result for row in ActivityPubLog.query.order_by(ActivityPubLog.id)] == ['success', 'ignored']


@pytest.mark.parametrize('own', [False, True], ids=['another community', 'its own community'])
@pytest.mark.parametrize('kind', ['Like', 'EmojiReact', 'Dislike', 'PollVote'])
def test_an_announced_vote_is_taken_only_from_the_posts_community(app, db_session, monkeypatch, kind, own):
    """An Announce names the voter, which is only the announcer's word: another community could vote for anyone."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    voter, post, choice = _seed_poll_scenario()
    announcer = post.community if own else make_community('elsewhere', host='elsewhere.example')
    announcer.ap_fetched_at = voter.ap_fetched_at = utcnow()
    db.session.commit()
    extra = {'choice_text': choice.choice_text} if kind == 'PollVote' else {'content': '\U0001F44D'} if kind == 'EmojiReact' else {}

    dispatch(inbox_activity(announcer, activity_type='Announce',
                            object=inbox_activity(voter, activity_type=kind, object=post.ap_id, **extra)))

    votes = PollChoiceVote.query.count() if kind == 'PollVote' else PostVote.query.filter_by(post_id=post.id).count()
    log = ActivityPubLog.query.one()
    assert votes == (1 if own else 0)
    assert log.result == ('success' if own else 'failure')
    if not own:
        assert log.exception_message == 'Announced by a different community'
