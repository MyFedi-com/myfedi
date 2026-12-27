"""The inbox dispatcher's Create/Update arm: an object given only as a URL, chat messages, poll votes sent as Notes, the
checks before content is stored, PeerTube video edits, community updates, and Creates announced by a feed.

What the arm hands work to (`process_chat`, `process_new_content` and others) is mostly doubled, so those tests show
only which path was chosen. Poll votes are really recorded.
"""
from datetime import timedelta

import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.models import ActivityPubLog, utcnow
from tests.factories import (inbox_activity, make_community, make_community_member,
                             make_feed, make_instance, make_poll, make_poll_choice,
                             make_post, make_site, make_user, seed_community_owner)
from tests.test_inbox_dispatch_lock_delete import record_moderation
from tests.test_inbox_dispatch_preamble import dispatch


def create_activity(actor, obj, *, activity_type='Create', **outer):
    """A Create (or Update) from `actor` whose `object` is `obj`: a dict, or a bare string for an object named by URL.
    """
    return inbox_activity(actor, activity_type=activity_type, object=obj, **outer)


def test_an_unverifiable_string_object_logs_the_refusal_reason(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    author = make_user(instance, 'author')
    monkeypatch.setattr(activitypub_routes, 'verify_object_from_source',
                        lambda activity: (None, 'host mismatch'))

    dispatch(create_activity(author, 'https://peer.example/objects/1'))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Could not verify unsigned request from source: host mismatch'


def test_a_verified_string_object_continues_into_the_normal_path(app, db_session, monkeypatch):
    """The double returns a ChatMessage, so reaching `process_chat` shows that processing went on."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    author = make_user(instance, 'author')

    def fake_verify(activity):
        activity['object'] = {'type': 'ChatMessage', 'id': 'https://peer.example/pm/1'}
        return activity, None

    monkeypatch.setattr(activitypub_routes, 'verify_object_from_source', fake_verify)
    calls = record_moderation(monkeypatch, 'process_chat')

    dispatch(create_activity(author, 'https://peer.example/objects/1'))

    assert len(calls['process_chat']) == 1


def test_a_chat_message_object_delegates_to_process_chat_and_returns(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    author = make_user(instance, 'author')
    calls = record_moderation(monkeypatch, 'process_chat', 'process_new_content')

    activity = create_activity(author, {'type': 'ChatMessage', 'id': 'https://peer.example/pm/1'})
    dispatch(activity)

    assert len(calls['process_chat']) == 1
    args, kwargs = calls['process_chat'][0]
    from sqlalchemy import inspect as sa_inspect
    assert sa_inspect(args[0]).identity[0] == author.id
    assert args[2] is activity
    assert calls['process_new_content'] == []


def seed_poll_post(host='peer.example', choice_text='yes', local_author=False):
    """A post with a poll of one choice, and a voter. Returns (instance, voter, post, poll, choice). `local_author`
    makes the post's author local, not the voter.
    """
    instance = seed_community_owner(host)
    community = make_community(host=host)
    if local_author:
        author = make_user(None, 'localauthor', local=True)
    else:
        author = make_user(instance, 'author')
    voter = make_user(instance, 'voter')
    voter.ap_domain = host  # the permission check finds the voter's instance by ap_domain
    post = make_post(community, author, f'https://{host}/post/1')
    poll = make_poll(post)
    choice = make_poll_choice(post, choice_text)
    db.session.commit()
    return instance, voter, post, poll, choice


def poll_note(post_ap_id, choice_text, **extra):
    """A Note shaped as a poll vote: it has `name`, `inReplyTo` and `attributedTo`, and no `published`. Keywords add or
    override fields.
    """
    obj = {'type': 'Note', 'name': choice_text, 'inReplyTo': post_ap_id,
           'attributedTo': 'https://peer.example/u/voter'}
    obj.update(extra)
    return obj


def test_a_poll_shaped_note_is_selected_and_records_the_vote(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, voter, post, poll, choice = seed_poll_post()
    calls = record_moderation(monkeypatch, 'process_new_content')

    dispatch(create_activity(voter, poll_note(post.ap_id, 'yes')))

    from app.models import PollChoiceVote
    db.session.expire_all()
    vote = db_session.query(PollChoiceVote).filter_by(user_id=voter.id).one()
    assert vote.choice_id == choice.id
    assert calls['process_new_content'] == []

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


@pytest.mark.parametrize('breaker,description', [
    ({'type': 'Article'}, 'type is not Note'),
    ({'name': None}, 'name absent'),
    ({'inReplyTo': None}, 'inReplyTo absent'),
    ({'attributedTo': None}, 'attributedTo absent'),
    ({'published': '2026-01-01T00:00:00Z'}, 'published present'),
])
def test_breaking_any_one_conjunct_leaves_the_poll_path(app, db_session, monkeypatch, breaker, description):
    """Each case breaks one of the five conditions that make a Note a vote. None in `breaker` means "delete this key".
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, voter, post, poll, choice = seed_poll_post()
    obj = poll_note(post.ap_id, 'yes')
    for key, value in breaker.items():
        if value is None:
            obj.pop(key)
        else:
            obj[key] = value

    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: None)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    monkeypatch.setattr(activitypub_routes, 'process_chat', lambda *a, **k: False)
    calls = record_moderation(monkeypatch, 'process_new_content')

    dispatch(create_activity(voter, obj))

    from app.models import PollChoiceVote
    assert db_session.query(PollChoiceVote).count() == 0, description
    assert len(calls['process_new_content']) == 1, description


def test_a_poll_shaped_note_for_an_unknown_post_falls_through_to_content(app, db_session, monkeypatch):
    """A Note with the shape of a vote that matches no poll is an ordinary reply, and must not be lost."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, voter, post, poll, choice = seed_poll_post()
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: None)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    calls = record_moderation(monkeypatch, 'process_new_content')

    dispatch(create_activity(voter, poll_note('https://peer.example/post/404', 'yes')))

    assert len(calls['process_new_content']) == 1
    assert ActivityPubLog.query.filter_by(exception_message='Poll vote for an unknown post').count() == 0


def test_a_poll_shaped_note_on_a_post_with_no_poll_falls_through_to_content(app, db_session, monkeypatch):
    """With no poll there is nothing to vote in, so this is a reply. An unknown choice of a real poll is a refused vote
    instead.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    community = make_community(host='peer.example')
    author = make_user(instance, 'author')
    voter = make_user(instance, 'voter')
    post = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: None)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    calls = record_moderation(monkeypatch, 'process_new_content')

    dispatch(create_activity(voter, poll_note(post.ap_id, 'yes')))

    assert len(calls['process_new_content']) == 1
    assert ActivityPubLog.query.filter_by(exception_message='Poll vote for a post with no poll').count() == 0


def test_a_poll_vote_for_an_unknown_choice_is_now_logged(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, voter, post, poll, choice = seed_poll_post(choice_text='yes')

    dispatch(create_activity(voter, poll_note(post.ap_id, 'maybe')))

    from app.models import PollChoiceVote
    assert db_session.query(PollChoiceVote).count() == 0
    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Poll vote for an unknown choice'


def test_a_second_note_vote_in_a_single_mode_poll_replaces_the_first(app, db_session, monkeypatch):
    instance, voter, post, poll, yes = seed_poll_post(choice_text='yes')
    no = make_poll_choice(post, 'no', sort_order=1)

    dispatch(create_activity(voter, poll_note(post.ap_id, 'yes')))
    dispatch(create_activity(voter, poll_note(post.ap_id, 'no')))

    from app.models import PollChoice, PollChoiceVote
    db.session.expire_all()
    assert [v.choice_id for v in db_session.query(PollChoiceVote).filter_by(user_id=voter.id)] == [no.id]
    assert db.session.get(PollChoice, yes.id).num_votes == 0
    assert db.session.get(PollChoice, no.id).num_votes == 1


def test_a_poll_vote_from_a_banned_instance_is_refused(app, db_session, monkeypatch):
    """The actor lookup already turns away an actor from a banned instance, so `instance_banned` is patched in routes to
    reach this arm's own check.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, voter, post, poll, choice = seed_poll_post()
    monkeypatch.setattr(activitypub_routes, 'instance_banned', lambda domain: domain == instance.domain)

    dispatch(create_activity(voter, poll_note(post.ap_id, 'yes')))

    from app.models import PollChoiceVote
    assert db_session.query(PollChoiceVote).count() == 0
    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Cannot rate this'


def test_a_note_poll_vote_from_a_user_who_may_not_reply_is_refused(app, db_session, monkeypatch):
    """Voting needs the same permission as replying."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, voter, post, poll, choice = seed_poll_post()
    voter.ban_comments = True
    db.session.commit()

    dispatch(create_activity(voter, poll_note(post.ap_id, 'yes')))

    from app.models import PollChoiceVote
    assert db_session.query(PollChoiceVote).count() == 0
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Not allowed to vote in this poll'


def test_a_poll_vote_on_a_local_authors_post_stamps_it_and_schedules_an_edit(app, db_session, monkeypatch):
    """A poll of ours must tell other servers its new totals, so a vote sends out an edit of the post."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, voter, post, poll, choice = seed_poll_post(local_author=True)
    stale = utcnow() - timedelta(days=3)
    post.edited_at = stale
    db.session.commit()
    post_id = post.id

    calls = record_moderation(monkeypatch, 'task_selector')

    dispatch(create_activity(voter, poll_note(post.ap_id, 'yes')))

    db.session.expire_all()
    assert db.session.get(type(post), post_id).edited_at > stale
    assert len(calls['task_selector']) == 1
    args, kwargs = calls['task_selector'][0]
    assert args[0] == 'edit_post'
    assert kwargs['post_id'] == post_id


def test_a_poll_vote_on_a_remote_authors_post_neither_stamps_nor_schedules(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, voter, post, poll, choice = seed_poll_post(local_author=False)
    stale = utcnow() - timedelta(days=3)
    post.edited_at = stale
    db.session.commit()
    post_id = post.id

    calls = record_moderation(monkeypatch, 'task_selector')

    dispatch(create_activity(voter, poll_note(post.ap_id, 'yes')))

    db.session.expire_all()
    assert db.session.get(type(post), post_id).edited_at == stale
    assert calls['task_selector'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_an_unresolvable_community_falls_back_to_process_chat_and_returns(app, db_session, monkeypatch):
    """A True from `process_chat` means it handled the activity, so the arm must stop before the domain check."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    author = make_user(instance, 'author')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: None)
    monkeypatch.setattr(activitypub_routes, 'process_chat', lambda *a, **k: True)
    calls = record_moderation(monkeypatch, 'ensure_domains_match')

    dispatch(create_activity(author, {'type': 'Page', 'id': 'https://peer.example/post/1'}))

    assert calls['ensure_domains_match'] == []


def test_a_falsy_process_chat_continues_into_the_domain_check(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    author = make_user(instance, 'author')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: None)
    monkeypatch.setattr(activitypub_routes, 'process_chat', lambda *a, **k: False)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: False)

    dispatch(create_activity(author, {'type': 'Page', 'id': 'https://peer.example/post/1'}))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Domains do not match'


def test_a_mismatched_domain_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    community = make_community(host='peer.example')
    author = make_user(instance, 'author')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: False)
    calls = record_moderation(monkeypatch, 'process_new_content')

    dispatch(create_activity(author, {'type': 'Page', 'id': 'https://peer.example/post/1'}))

    assert calls['process_new_content'] == []
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Domains do not match'


def test_a_remote_create_into_a_local_only_community_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    community = make_community(host='peer.example')
    community.local_only = True
    db.session.commit()
    author = make_user(instance, 'author')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    calls = record_moderation(monkeypatch, 'process_new_content')

    dispatch(create_activity(author, {'type': 'Page', 'id': 'https://peer.example/post/1'}))

    assert calls['process_new_content'] == []
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Remote Create in local_only community'


def test_a_remote_create_into_a_non_local_only_community_proceeds_to_content(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    community = make_community(host='peer.example')
    community.local_only = False
    db.session.commit()
    author = make_user(instance, 'author')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    calls = record_moderation(monkeypatch, 'process_new_content')

    dispatch(create_activity(author, {'type': 'Page', 'id': 'https://peer.example/post/1'}))

    assert len(calls['process_new_content']) == 1
    assert ActivityPubLog.query.filter_by(exception_message='Remote Create in local_only community').count() == 0


@pytest.mark.parametrize('object_type', ['Page', 'Article', 'Link', 'Question', 'Event'])
def test_each_new_content_type_reaches_process_new_content(app, db_session, monkeypatch, object_type):
    """Note is left out because the poll tests above cover it."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    community = make_community(host='peer.example')
    author = make_user(instance, 'author')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    calls = record_moderation(monkeypatch, 'process_new_content')

    dispatch(create_activity(author, {'type': object_type, 'id': 'https://peer.example/post/1'}))

    assert len(calls['process_new_content']) == 1
    args, kwargs = calls['process_new_content'][0]
    assert args[4] is False        # announced


def test_an_unacceptable_object_type_names_itself_in_the_failure(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    community = make_community(host='peer.example')
    author = make_user(instance, 'author')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)

    dispatch(create_activity(author, {'type': 'Tombstone', 'id': 'https://peer.example/x/1'}))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Unacceptable type (create): Tombstone'


def test_a_create_of_a_group_is_unacceptable_because_the_group_branch_requires_update(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    community = make_community(host='peer.example')
    author = make_user(instance, 'author')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    calls = record_moderation(monkeypatch, 'refresh_community_profile')

    dispatch(create_activity(author, {'type': 'Group', 'id': community.ap_profile_id}))

    assert calls['refresh_community_profile'] == []
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Unacceptable type (create): Group'


def _seed_video_post(host='peer.example'):
    instance = seed_community_owner(host)
    community = make_community(host=host)
    owner = make_user(instance, 'owner')
    post = make_post(community, owner, f'https://{host}/videos/watch/1')
    db.session.commit()
    return instance, community, owner, post


def test_a_peertube_video_edit_by_its_owner_updates_the_post(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, owner, post = _seed_video_post()
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    calls = record_moderation(monkeypatch, 'update_post_from_activity')

    dispatch(create_activity(owner, {'type': 'Video', 'id': post.ap_id}, activity_type='Update'))

    assert len(calls['update_post_from_activity']) == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_a_peertube_video_edit_by_another_user_is_denied(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, owner, post = _seed_video_post()
    interloper = make_user(instance, 'interloper')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    calls = record_moderation(monkeypatch, 'update_post_from_activity')

    dispatch(create_activity(interloper, {'type': 'Video', 'id': post.ap_id}, activity_type='Update'))

    assert calls['update_post_from_activity'] == []
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Edit attempt denied'


def test_a_peertube_video_update_for_an_unknown_post_is_ignored(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, owner, post = _seed_video_post()
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)

    dispatch(create_activity(owner, {'type': 'Video', 'id': 'https://peer.example/videos/watch/404'},
                             activity_type='Update'))

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Update of unknown media object'


def test_a_group_update_from_a_non_moderator_of_a_LOCAL_community_is_refused(app, db_session, monkeypatch):
    """The community is local because `make_community` leaves `ap_id` unset, not because of its host."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    local_community = make_community(host=app.config['SERVER_NAME'])
    outsider = make_user(instance, 'outsider')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: local_community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    calls = record_moderation(monkeypatch, 'refresh_community_profile')

    dispatch(create_activity(outsider, {'type': 'Group', 'id': local_community.ap_profile_id},
                             activity_type='Update'))

    assert calls['refresh_community_profile'] == []
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Comm edit by non-moderator'


def test_a_user_signed_group_update_of_a_REMOTE_community_is_refused(app, db_session, monkeypatch):
    """A remote community's document is taken only from the community itself, or any user could rewrite its profile.
    `ap_id` is set because without it the community counts as local.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    remote_community = make_community(host='peer.example')
    remote_community.ap_id = 'https://peer.example/c/microblogs'
    db.session.commit()
    editor = make_user(instance, 'editor')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: remote_community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    calls = record_moderation(monkeypatch, 'refresh_community_profile',
                              'announce_activity_to_followers')

    dispatch(create_activity(editor, {'type': 'Group', 'id': remote_community.ap_profile_id},
                             activity_type='Update'))

    assert calls['refresh_community_profile'] == []
    assert calls['announce_activity_to_followers'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Update of a remote Group not sent by the Group'


def test_a_group_update_from_a_LOCAL_communitys_moderator_refreshes_and_announces(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    local_community = make_community(host=app.config['SERVER_NAME'])
    editor = make_user(instance, 'editor')
    make_community_member(editor, local_community, is_moderator=True)
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: local_community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    # a local community applies the edit at once, then relays its own actor document
    calls = record_moderation(monkeypatch, 'refresh_community_profile', 'refresh_community_profile_task',
                              'announce_activity_to_followers')

    dispatch(create_activity(editor, {'type': 'Group', 'id': local_community.ap_profile_id},
                             activity_type='Update'))

    assert calls['refresh_community_profile'] == []
    assert len(calls['refresh_community_profile_task']) == 1
    assert len(calls['announce_activity_to_followers']) == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def _seed_feed_announcer(host='peer.example'):
    """A Feed that can announce, and its instance. A feed's Announce leaves the arm with neither a user nor a community,
    and it must refuse that before anything reads one of them.
    """
    make_site()
    instance = make_instance(host)
    feed = make_feed(instance)
    return instance, feed


def announced_create(feed, inner_object, *, inner_type='Create'):
    """An Announce sent by a feed, wrapping a Create or Update. The inner activity has no `actor`, which a
    feed's Announce does not need while the inner id is on the feed's own host.
    """
    return inbox_activity(feed, activity_type='Announce',
                          object={'id': f'{feed.ap_profile_id}/activities/inner',
                                  'type': inner_type,
                                  'object': inner_object})


def test_a_feed_announced_group_update_is_refused_instead_of_crashing_on_a_none_community(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, feed = _seed_feed_announcer()
    calls = record_moderation(monkeypatch, 'refresh_community_profile')

    activity = announced_create(feed,
                                {'type': 'Group', 'id': 'https://peer.example/c/books'},
                                inner_type='Update')

    dispatch(activity)

    assert calls['refresh_community_profile'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Cannot process Create/Update: no user or community resolved'


def test_a_feed_announced_poll_vote_is_refused_instead_of_crashing_on_a_none_user(
        app, db_session, monkeypatch):
    """The post, poll and choice all exist, so only the missing user stops the vote. `author` is created before the
    community because `make_community` needs a user with id 1.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, feed = _seed_feed_announcer()
    author = make_user(instance, 'author')
    community = make_community(host='peer.example')
    post = make_post(community, author, 'https://peer.example/post/1')
    make_poll(post)
    make_poll_choice(post, 'yes')
    db.session.commit()

    activity = announced_create(feed, poll_note(post.ap_id, 'yes'))

    dispatch(activity)

    from app.models import PollChoiceVote
    assert db_session.query(PollChoiceVote).count() == 0
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Cannot process Create/Update: no user or community resolved'


def test_a_feed_announced_page_is_refused_instead_of_reaching_process_new_content(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, feed = _seed_feed_announcer()
    calls = record_moderation(monkeypatch, 'process_new_content')

    dispatch(announced_create(feed, {'type': 'Page', 'id': 'https://peer.example/post/1'}))

    assert calls['process_new_content'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Cannot process Create/Update: no user or community resolved'


def test_a_feed_announced_chat_message_is_refused_instead_of_crashing_on_a_none_user(
        app, db_session, monkeypatch):
    """Chat messages are handled first in the arm, so the refusal must come before them too."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, feed = _seed_feed_announcer()
    calls = record_moderation(monkeypatch, 'process_chat')

    activity = announced_create(feed, {'type': 'ChatMessage', 'id': 'https://peer.example/pm/1'})

    dispatch(activity)

    assert calls['process_chat'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Cannot process Create/Update: no user or community resolved'
