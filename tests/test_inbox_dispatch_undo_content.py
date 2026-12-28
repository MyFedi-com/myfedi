"""The inbox dispatcher's Undo arm for content: undoing a Delete (of a post, a comment or a private message), a Like or
Dislike, a boost and a chosen answer, and an Undo it cannot handle.

For a Delete, `find_liked_object` runs for real, so the content is found by its `ap_id`. The functions that restore a
post or comment and undo a vote or a boost are doubled; restoring a private message and clearing an answer run for real.
"""
import contextlib

import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.models import ActivityPubLog, ChatMessage, InstanceRole, PostReply, PostVote, utcnow
from tests.factories import (inbox_activity, make_chat_message, make_community,
                             make_community_member, make_instance, make_post, make_post_reply, make_post_vote, make_user,
                             seed_community_owner)
from tests.test_inbox_dispatch_lock_delete import record_moderation
from tests.test_inbox_dispatch_preamble import dispatch


def install_lock_only_redis(monkeypatch):
    """Replace `app.redis_client` with a double whose lock does nothing, for tests that choose an answer. fakeredis
    cannot serve here: releasing a redis-py lock needs Lua scripting, which it lacks.
    """

    class LockOnlyRedis:
        def lock(self, *args, **kwargs):
            return contextlib.nullcontext()

        def set(self, *args, **kwargs):  # mark_site_active: new content sets the site's ETag clock
            return True

        def get(self, *args, **kwargs):
            return None

        def delete(self, *args, **kwargs):   # a profile refresh lets go of its lock
            return 1

    monkeypatch.setattr('app.redis_client', LockOnlyRedis())


def undo_activity(actor, inner_type, inner_object, **inner):
    """An Undo by `actor` of an activity of type `inner_type` about `inner_object`. Keywords add fields to the inner
    activity.
    """
    obj = {'type': inner_type, 'object': inner_object}
    obj.update(inner)
    return inbox_activity(actor, activity_type='Undo', object=obj)


def test_undo_delete_restores_a_deleted_post_and_announces_it(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    author = make_user(instance, 'author')
    community = make_community(host='peer.example')
    post = make_post(community, author, 'https://peer.example/post/1')
    post.deleted = True
    db.session.commit()

    calls = record_moderation(monkeypatch, 'restore_post_or_comment',
                              'announce_activity_to_followers')

    dispatch(undo_activity(author, 'Delete', post.ap_id))

    assert len(calls['restore_post_or_comment']) == 1
    args, kwargs = calls['restore_post_or_comment'][0]
    restorer_arg, to_restore_arg = args[0], args[1]
    assert restorer_arg.id == author.id
    assert to_restore_arg.id == post.id
    assert len(calls['announce_activity_to_followers']) == 1


def test_undo_delete_inside_an_announce_does_not_announce_again(app, db_session, monkeypatch):
    """The community that announced the Undo has already sent it to its own followers."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    author = make_user(instance, 'author')
    community = make_community(host='peer.example')
    community.ap_fetched_at = utcnow()
    post = make_post(community, author, 'https://peer.example/post/1')
    post.deleted = True
    db.session.commit()

    calls = record_moderation(monkeypatch, 'restore_post_or_comment',
                              'announce_activity_to_followers')

    inner_undo = undo_activity(author, 'Delete', post.ap_id)
    activity = inbox_activity(community, activity_type='Announce', object=inner_undo)

    dispatch(activity)

    assert len(calls['restore_post_or_comment']) == 1
    args, kwargs = calls['restore_post_or_comment'][0]
    restorer_arg, to_restore_arg = args[0], args[1]
    assert restorer_arg.id == author.id
    assert to_restore_arg.id == post.id
    assert calls['announce_activity_to_followers'] == []


def test_undo_delete_of_content_that_is_not_deleted_is_ignored(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    author = make_user(instance, 'author')
    community = make_community(host='peer.example')
    post = make_post(community, author, 'https://peer.example/post/1')
    post.deleted = False
    db.session.commit()

    calls = record_moderation(monkeypatch, 'restore_post_or_comment',
                              'announce_activity_to_followers')

    dispatch(undo_activity(author, 'Delete', post.ap_id))

    assert calls['restore_post_or_comment'] == []
    assert calls['announce_activity_to_followers'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Activity about local content which is already restored'


def test_undo_delete_passes_the_summary_as_the_reason(app, db_session, monkeypatch):
    """The reason is on the inner Delete, not on the Undo."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    author = make_user(instance, 'author')
    community = make_community(host='peer.example')
    post = make_post(community, author, 'https://peer.example/post/1')
    post.deleted = True
    db.session.commit()

    calls = record_moderation(monkeypatch, 'restore_post_or_comment',
                              'announce_activity_to_followers')

    dispatch(undo_activity(author, 'Delete', post.ap_id, summary='a good reason'))

    args, kwargs = calls['restore_post_or_comment'][0]
    assert args[4] == 'a good reason'


def test_undo_delete_without_a_summary_passes_an_empty_reason(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    author = make_user(instance, 'author')
    community = make_community(host='peer.example')
    post = make_post(community, author, 'https://peer.example/post/1')
    post.deleted = True
    db.session.commit()

    calls = record_moderation(monkeypatch, 'restore_post_or_comment',
                              'announce_activity_to_followers')

    dispatch(undo_activity(author, 'Delete', post.ap_id))

    args, kwargs = calls['restore_post_or_comment'][0]
    assert args[4] == ''


def test_undo_delete_restores_a_deleted_private_message(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    sender = make_user(instance, 'sender')
    recipient = make_user(None, 'recipient', local=True)
    message = make_chat_message(sender, recipient, 'https://peer.example/pm/1', deleted=True)
    message_id = message.id

    dispatch(undo_activity(sender, 'Delete', 'https://peer.example/pm/1'))

    db.session.expire_all()
    assert db.session.get(ChatMessage, message_id).deleted is False
    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert 'https://peer.example/pm/1' in log.exception_message


def test_undo_delete_does_not_restore_a_private_message_sent_by_someone_else(app, db_session, monkeypatch):
    """Nothing is logged either: the message is looked up by its sender, so for anyone else it does not exist."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    sender = make_user(instance, 'sender')
    interloper = make_user(instance, 'interloper')
    recipient = make_user(None, 'recipient', local=True)
    message = make_chat_message(sender, recipient, 'https://peer.example/pm/1', deleted=True)
    message_id = message.id

    dispatch(undo_activity(interloper, 'Delete', 'https://peer.example/pm/1'))

    db.session.expire_all()
    assert db.session.get(ChatMessage, message_id).deleted is True
    assert ActivityPubLog.query.count() == 0


def test_undo_delete_reads_the_kbin_dict_object_shape(app, db_session, monkeypatch):
    """kbin sends the deleted object as a dict, Lemmy as a bare id."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    sender = make_user(instance, 'sender')
    recipient = make_user(None, 'recipient', local=True)
    message = make_chat_message(sender, recipient, 'https://peer.example/pm/1', deleted=True)
    message_id = message.id

    dispatch(undo_activity(sender, 'Delete', {'id': 'https://peer.example/pm/1',
                                              'type': 'Note'}))

    db.session.expire_all()
    assert db.session.get(ChatMessage, message_id).deleted is False


def test_undo_like_calls_undo_vote_with_both_objects_none_and_announces_batchable(app, db_session, monkeypatch):
    """`undo_vote` finds the target itself from the id. A vote may be announced in a batch with others."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    voter = make_user(instance, 'voter')
    community = make_community(host='peer.example')
    post = make_post(community, voter, 'https://peer.example/post/1')

    calls = record_moderation(monkeypatch, 'announce_activity_to_followers')
    seen_undo_vote_args = []

    def fake_undo_vote(comment, post_, target_ap_id, user):
        seen_undo_vote_args.append((comment, post_))
        return post

    monkeypatch.setattr(activitypub_routes, 'undo_vote', fake_undo_vote)

    dispatch(undo_activity(voter, 'Like', 'https://peer.example/post/1'))

    assert seen_undo_vote_args == [(None, None)]
    assert len(calls['announce_activity_to_followers']) == 1
    args, kwargs = calls['announce_activity_to_followers'][0]
    assert kwargs.get('can_batch') is True

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_undo_dislike_takes_the_same_branch_as_undo_like(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    voter = make_user(instance, 'voter')
    community = make_community(host='peer.example')
    post = make_post(community, voter, 'https://peer.example/post/1')

    record_moderation(monkeypatch, 'announce_activity_to_followers')
    monkeypatch.setattr(activitypub_routes, 'undo_vote',
                        lambda comment, post_, target_ap_id, user, emoji=None: post)

    dispatch(undo_activity(voter, 'Dislike', 'https://peer.example/post/1'))

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_undo_like_of_an_unfound_object_logs_failure_with_the_uri(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    voter = make_user(instance, 'voter')

    calls = record_moderation(monkeypatch, 'announce_activity_to_followers')
    monkeypatch.setattr(activitypub_routes, 'undo_vote',
                        lambda comment, post_, target_ap_id, user, emoji=None: None)

    dispatch(undo_activity(voter, 'Like', 'https://peer.example/post/404'))

    assert calls['announce_activity_to_followers'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Unfound object https://peer.example/post/404'


def test_undo_announce_undoes_a_boost_via_the_outer_actor(app, db_session, monkeypatch):
    """Only the outer activity is signed, so the inner object's actor must not decide whose boost is undone."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    booster = make_user(instance, 'booster')
    impostor = make_user(instance, 'impostor')
    community = make_community(host='peer.example')
    post = make_post(community, booster, 'https://peer.example/post/1')

    seen = {}

    def fake_undo_boost(target_ap_id, user):
        seen['target'] = target_ap_id
        seen['user_id'] = user.id
        return post

    monkeypatch.setattr(activitypub_routes, 'undo_boost', fake_undo_boost)
    monkeypatch.setattr(activitypub_routes, 'announce_target_uri',
                        lambda activity: 'https://peer.example/post/1')

    # set here because `undo_activity` has a parameter named `actor` already
    activity = undo_activity(booster, 'Announce', 'https://peer.example/post/1')
    activity['object']['actor'] = impostor.ap_profile_id

    dispatch(activity)

    assert seen['user_id'] == booster.id
    assert seen['target'] == 'https://peer.example/post/1'
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_undo_announce_of_an_unfound_post_is_ignored(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    booster = make_user(instance, 'booster')

    monkeypatch.setattr(activitypub_routes, 'undo_boost', lambda target_ap_id, user: None)
    monkeypatch.setattr(activitypub_routes, 'announce_target_uri',
                        lambda activity: 'https://peer.example/post/404')

    dispatch(undo_activity(booster, 'Announce', 'https://peer.example/post/404'))

    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert 'https://peer.example/post/404' in log.exception_message


def test_undo_choose_answer_clears_the_answer_flag(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    install_lock_only_redis(monkeypatch)
    instance = seed_community_owner('peer.example')
    author = make_user(instance, 'author')
    community = make_community(host='peer.example')
    post = make_post(community, author, 'https://peer.example/post/1')
    reply = make_post_reply(post, author)
    reply.ap_id = 'https://peer.example/comment/1'
    reply.answer = True
    db.session.commit()
    reply_id = reply.id

    dispatch(undo_activity(author, 'ChooseAnswer', 'https://peer.example/comment/1'))

    db.session.expire_all()
    assert db.session.get(type(reply), reply_id).answer is False
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def _chosen_answer(monkeypatch):
    """A chosen answer by `answerer` to a post by `asker`, both on peer.example. Returns (instance, reply)."""
    install_lock_only_redis(monkeypatch)
    instance = seed_community_owner('peer.example')
    community = make_community(host='peer.example')
    community.instance_id = instance.id
    post = make_post(community, make_user(instance, 'asker'), 'https://peer.example/post/1')
    reply = make_post_reply(post, make_user(instance, 'answerer'))
    reply.ap_id = 'https://peer.example/comment/1'
    reply.answer = True
    db.session.commit()
    return instance, reply


@pytest.mark.parametrize('sender', ['stranger', "the reply's author", 'an admin of another server'])
def test_undo_choose_answer_is_refused_to_who_may_not_choose(app, db_session, monkeypatch, sender):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, reply = _chosen_answer(monkeypatch)
    actor = reply.author
    if sender == 'stranger':
        actor = make_user(instance, 'stranger')
    elif sender == 'an admin of another server':
        elsewhere = make_instance('elsewhere.example')
        actor = make_user(elsewhere, 'boss')
        db.session.add(InstanceRole(instance_id=elsewhere.id, user_id=actor.id, role='admin'))
    db.session.commit()
    reply_id = reply.id

    dispatch(undo_activity(actor, 'ChooseAnswer', 'https://peer.example/comment/1'))

    db.session.expire_all()
    assert db.session.get(PostReply, reply_id).answer is True
    log = ActivityPubLog.query.one()
    assert (log.result, log.exception_message) == ('ignored', 'Cannot unset answer')


@pytest.mark.parametrize('sender', ['asker', 'moderator', "an admin of the community's server"])
def test_undo_choose_answer_is_accepted_from_who_may_choose(app, db_session, monkeypatch, sender):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, reply = _chosen_answer(monkeypatch)
    actor = reply.post.author if sender == 'asker' else make_user(instance, 'staff')
    if sender == 'moderator':
        make_community_member(actor, reply.community, is_moderator=True)
    elif sender != 'asker':
        db.session.add(InstanceRole(instance_id=instance.id, user_id=actor.id, role='admin'))
    db.session.commit()
    reply_id = reply.id

    dispatch(undo_activity(actor, 'ChooseAnswer', 'https://peer.example/comment/1'))

    db.session.expire_all()
    assert db.session.get(PostReply, reply_id).answer is False
    assert ActivityPubLog.query.one().result == 'success'


@pytest.mark.parametrize('undo', [False, True], ids=['choose', 'undo'])
@pytest.mark.parametrize('own', [False, True], ids=['another community', 'its own community'])
def test_an_announced_answer_is_taken_only_from_the_questions_community(app, db_session, monkeypatch, own, undo):
    """An Announce names the asker as the inner actor, which only the question's own community can vouch for."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, reply = _chosen_answer(monkeypatch)
    reply.answer = undo
    asker = reply.post.author
    announcer = reply.community if own else make_community('elsewhere', host='elsewhere.example')
    announcer.ap_fetched_at = asker.ap_fetched_at = utcnow()
    db.session.commit()
    reply_id = reply.id
    inner = undo_activity(asker, 'ChooseAnswer', reply.ap_id) if undo else \
        inbox_activity(asker, activity_type='ChooseAnswer', object=reply.ap_id)

    dispatch(inbox_activity(announcer, activity_type='Announce', object=inner))

    db.session.expire_all()
    assert db.session.get(PostReply, reply_id).answer is (undo != own)
    log = ActivityPubLog.query.one()
    assert log.result == ('success' if own else 'failure')
    if not own:
        assert log.exception_message == 'Announced by a different community'


def test_undo_choose_answer_for_an_unknown_reply_logs_nothing(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    install_lock_only_redis(monkeypatch)
    instance = make_instance('peer.example')
    author = make_user(instance, 'author')

    dispatch(undo_activity(author, 'ChooseAnswer', 'https://peer.example/comment/404'))

    assert ActivityPubLog.query.count() == 0


def test_an_undo_of_an_unrecognised_type_falls_through_to_monitor(app, db_session, monkeypatch):
    """The dispatcher does handle a Move, but not the Undo of one."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    actor = make_user(instance, 'actor')

    dispatch(undo_activity(actor, 'Move', 'https://peer.example/u/someone'))

    log = ActivityPubLog.query.one()
    assert log.result == 'processing'
    assert log.exception_message == 'Unmatched activity'


@pytest.mark.parametrize('inner_object, message', [
    ('https://peer.example/comment/1', 'Undo names by id an activity of its actor this instance does not know'),
    ({'id': 'https://peer.example/like/1'}, 'Undo object is not an activity with a type'),
], ids=['bare-string-unknown', 'dict-without-type'])
def test_an_undo_of_an_untyped_object_is_refused(app, db_session, monkeypatch, inner_object, message):
    """A bare string names the undone activity by its URI. It is refused here because no such activity was taken from
    this actor; tests/test_ap_security_undo_release.py covers one that was.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    author = make_user(instance, 'author')

    activity = inbox_activity(author, activity_type='Undo', object=inner_object)

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == message



@pytest.mark.parametrize('own', [False, True], ids=['another community', 'its own community'])
def test_an_announced_undo_of_a_vote_is_taken_only_from_the_posts_community(app, db_session, monkeypatch, own):
    """Another community could otherwise take back anyone's vote."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    voter = make_user(instance, 'voter')
    community = make_community(host='peer.example')
    post = make_post(community, make_user(instance, 'author'), 'https://peer.example/post/1')
    make_post_vote(voter, post, 1.0)
    announcer = community if own else make_community('elsewhere', host='elsewhere.example')
    announcer.ap_fetched_at = voter.ap_fetched_at = utcnow()
    db.session.commit()

    dispatch(inbox_activity(announcer, activity_type='Announce', object=undo_activity(voter, 'Like', post.ap_id)))

    assert PostVote.query.count() == (0 if own else 1)
    log = ActivityPubLog.query.one()
    assert log.result == ('success' if own else 'failure')
    if not own:
        assert log.exception_message == 'Announced by a different community'
