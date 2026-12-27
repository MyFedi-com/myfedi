"""The inbox dispatcher's Flag, Move and QuoteRequest arms, and the rollback and close that every arm ends with when it
fails.

A Move is allowed to the post's author, a moderator of the origin community, or an admin of its instance whose own
account is there too. Each of the three has a test in which only it holds.

Functions are patched on `activitypub_routes`, not where they are defined, because routes imports them by name.
"""
import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.models import ActivityPubLog, InstanceRole, Post, utcnow
from tests.factories import (inbox_activity, make_community, make_community_member, make_instance,
                             make_post, make_site, make_user)
from tests.test_inbox_dispatch_preamble import dispatch


def _seed_flag_scenario(host='peer.example'):
    """Returns (reporter, post): a post in a community, and someone else who can report it."""
    make_site()
    instance = make_instance(host)
    make_user(instance, 'community_owner')
    community = make_community(host=host)
    community.ap_fetched_at = utcnow()
    author = make_user(instance, 'author')
    reporter = make_user(instance, 'reporter')
    reporter.ap_fetched_at = utcnow()
    post = make_post(community, author, ap_id=f'https://{host}/objects/1')
    db.session.commit()
    return reporter, post


def test_a_flag_of_a_found_object_reports_it_and_announces(app, db_session, monkeypatch):
    """`process_report` is doubled because it notifies every site admin. tests/test_ap_federated_reports.py covers
    objects whose report is not recorded.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    reporter, post = _seed_flag_scenario()
    author_instance_id = post.author.instance_id

    # Read ids here: the dispatcher's session is closed by the time the test looks at them
    report_calls = []

    def record_process_report(user, reported, core_activity, session):
        report_calls.append({'user_id': user.id, 'reported_id': reported.id,
                             'core_activity': core_activity, 'session': session})
        # True means the report was recorded; the dispatcher logs success and announces only then
        return True

    monkeypatch.setattr(activitypub_routes, 'process_report', record_process_report)

    announce_calls = []

    def record_announce(*args, **kwargs):
        community, user, req_json = args[0], args[1], args[2]
        announce_calls.append({'community_id': community.id, 'user_id': user.id,
                               'request_json': req_json, 'kwargs': kwargs})

    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', record_announce)

    activity = inbox_activity(reporter, activity_type='Flag', object=post.ap_id,
                              summary='spam')

    dispatch(activity)

    assert len(report_calls) == 1
    call = report_calls[0]
    assert call['user_id'] == reporter.id
    assert call['reported_id'] == post.id
    assert call['core_activity'] is activity
    assert call['session'] is not None

    assert ActivityPubLog.query.one().result == 'success'

    assert len(announce_calls) == 1
    announce_call = announce_calls[0]
    assert announce_call['community_id'] == post.community_id
    assert announce_call['user_id'] == reporter.id
    assert announce_call['request_json'] is activity
    assert announce_call['kwargs'] == {'is_flag': True, 'admin_instance_id': author_instance_id}


def test_a_flag_of_missing_content_is_ignored(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    instance = make_instance('peer.example')
    reporter = make_user(instance, 'reporter')
    reporter.ap_fetched_at = utcnow()
    db.session.commit()

    report_calls = []
    monkeypatch.setattr(activitypub_routes, 'process_report',
                         lambda *args, **kwargs: report_calls.append(args))

    ap_id = 'https://peer.example/objects/does-not-exist'
    activity = inbox_activity(reporter, activity_type='Flag', object=ap_id, summary='spam')

    dispatch(activity)

    assert len(report_calls) == 0
    row = ActivityPubLog.query.one()
    assert row.result == 'ignored'
    assert row.exception_message == 'Report ignored due to missing content'


def _seed_move_scenario(host='peer.example'):
    """Returns (instance, origin_community, target_community, post, author). Both communities and the author are on the
    first instance, so a user made on it shares the origin community's `instance_id`.
    """
    make_site()
    instance = make_instance(host)
    make_user(instance, 'community_owner')
    origin_community = make_community('origincomm', host=host)
    origin_community.ap_fetched_at = utcnow()
    target_community = make_community('targetcomm', host=host)
    target_community.ap_fetched_at = utcnow()
    author = make_user(instance, 'author')
    post = make_post(origin_community, author, ap_id=f'https://{host}/objects/1')
    db.session.commit()
    return instance, origin_community, target_community, post, author


def test_a_move_by_the_post_author_moves_the_post(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, origin_community, target_community, post, author = _seed_move_scenario()
    author.ap_fetched_at = utcnow()
    db.session.commit()

    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    activity = inbox_activity(author, activity_type='Move', object=post.ap_id,
                              origin=origin_community.ap_profile_id,
                              target=target_community.ap_profile_id)

    dispatch(activity)

    db.session.expire_all()
    assert db.session.get(Post, post.id).community_id == target_community.id
    row = ActivityPubLog.query.one()
    assert row.result == 'success'
    assert row.exception_message == f'{author.user_name} moved post to {target_community.link()}'


def test_a_move_by_a_moderator_of_the_origin_community_moves_the_post(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, origin_community, target_community, post, author = _seed_move_scenario()
    mover = make_user(instance, 'moderator')
    mover.ap_fetched_at = utcnow()
    make_community_member(mover, origin_community, is_moderator=True)
    db.session.commit()

    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    activity = inbox_activity(mover, activity_type='Move', object=post.ap_id,
                              origin=origin_community.ap_profile_id,
                              target=target_community.ap_profile_id)

    dispatch(activity)

    db.session.expire_all()
    assert db.session.get(Post, post.id).community_id == target_community.id
    assert ActivityPubLog.query.one().result == 'success'


def test_a_move_by_an_instance_admin_of_the_origin_instance_moves_the_post(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, origin_community, target_community, post, author = _seed_move_scenario()
    mover = make_user(instance, 'admin')
    mover.ap_fetched_at = utcnow()
    db.session.add(InstanceRole(instance_id=origin_community.instance_id, user_id=mover.id, role='admin'))
    db.session.commit()

    assert mover.instance_id == origin_community.instance_id

    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    activity = inbox_activity(mover, activity_type='Move', object=post.ap_id,
                              origin=origin_community.ap_profile_id,
                              target=target_community.ap_profile_id)

    dispatch(activity)

    db.session.expire_all()
    assert db.session.get(Post, post.id).community_id == target_community.id
    assert ActivityPubLog.query.one().result == 'success'


def test_a_move_by_an_admin_role_scoped_to_the_origin_instance_but_whose_own_account_is_elsewhere_does_nothing(
        app, db_session, monkeypatch):
    """`Community.is_instance_admin` reads only the role, not where the user's account is. So a role on the origin
    instance is not enough by itself: the account must be there as well.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, origin_community, target_community, post, author = _seed_move_scenario()
    other_instance = make_instance('elsewhere.example')
    foreign_admin = make_user(other_instance, 'foreign_admin')
    foreign_admin.ap_fetched_at = utcnow()
    db.session.add(InstanceRole(instance_id=origin_community.instance_id,
                                user_id=foreign_admin.id, role='admin'))
    db.session.commit()

    assert foreign_admin.instance_id != origin_community.instance_id

    activity = inbox_activity(foreign_admin, activity_type='Move', object=post.ap_id,
                              origin=origin_community.ap_profile_id,
                              target=target_community.ap_profile_id)

    dispatch(activity)

    db.session.expire_all()
    assert db.session.get(Post, post.id).community_id == origin_community.id
    assert ActivityPubLog.query.one().exception_message == 'Move attempt denied'


def test_a_move_by_an_unrelated_user_is_refused_and_logged(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, origin_community, target_community, post, author = _seed_move_scenario()
    mover = make_user(instance, 'stranger')
    mover.ap_fetched_at = utcnow()
    db.session.commit()

    activity = inbox_activity(mover, activity_type='Move', object=post.ap_id,
                              origin=origin_community.ap_profile_id,
                              target=target_community.ap_profile_id)

    dispatch(activity)

    db.session.expire_all()
    assert db.session.get(Post, post.id).community_id == origin_community.id
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Move attempt denied'


def test_a_move_of_a_followers_only_post_is_refused_and_logged(app, db_session, monkeypatch):
    """Even its author cannot move a followers-only post to a new audience."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, origin_community, target_community, post, author = _seed_move_scenario()
    author.ap_fetched_at = utcnow()
    post.visibility = 'followers'
    db.session.commit()
    announced = []
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: announced.append(a))

    dispatch(inbox_activity(author, activity_type='Move', object=post.ap_id,
                            origin=origin_community.ap_profile_id, target=target_community.ap_profile_id))

    db.session.expire_all()
    assert db.session.get(Post, post.id).community_id == origin_community.id
    assert announced == []
    log = ActivityPubLog.query.one()
    assert (log.result, log.exception_message) == ('failure', 'A followers-only post cannot be moved')


def test_a_move_out_of_a_remote_community_moves_the_post_without_announcing(app, db_session, monkeypatch):
    """Only a local origin relays the Move to its followers; a remote origin's own instance does that."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, origin_community, target_community, post, author = _seed_move_scenario()
    author.ap_fetched_at = utcnow()
    origin_community.ap_id = f'https://{instance.domain}/c/origincomm'
    db.session.commit()
    assert not origin_community.is_local()
    announced = []
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: announced.append(a))

    dispatch(inbox_activity(author, activity_type='Move', object=post.ap_id,
                            origin=origin_community.ap_profile_id, target=target_community.ap_profile_id))

    db.session.expire_all()
    assert db.session.get(Post, post.id).community_id == target_community.id
    assert announced == []
    assert ActivityPubLog.query.one().result == 'success'


def test_a_move_naming_an_origin_the_post_is_not_in_is_refused_and_logged(app, db_session, monkeypatch):
    """The permission is asked of `origin`, so a moderator of their own community who names it as the origin of a post
    living elsewhere must not move that post.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, origin_community, target_community, post, author = _seed_move_scenario()
    theirs = make_community('theirs', host=instance.domain)
    theirs.ap_fetched_at = utcnow()
    mover = make_user(instance, 'othermod')
    mover.ap_fetched_at = utcnow()
    make_community_member(mover, theirs, is_moderator=True)
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    dispatch(inbox_activity(mover, activity_type='Move', object=post.ap_id,
                            origin=theirs.ap_profile_id, target=target_community.ap_profile_id))

    db.session.expire_all()
    assert db.session.get(Post, post.id).community_id == origin_community.id
    log = ActivityPubLog.query.one()
    assert (log.result, log.exception_message) == ('failure', "Move origin is not the post's community")


def test_a_move_whose_post_is_unknown_locally_is_resolved_remotely(app, db_session, monkeypatch):
    """Mastodon appends '/context' to a boosted object's id, so that suffix is removed before the search."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, origin_community, target_community, post, author = _seed_move_scenario()
    author.ap_fetched_at = utcnow()
    db.session.commit()

    resolve_calls = []
    post_id = post.id

    def fake_resolve(uri):
        resolve_calls.append(uri)
        # Read in the dispatcher's own session, as the real function would: a change to the test's copy of the post
        # would never be committed
        return db.session.get(Post, post_id)

    monkeypatch.setattr(activitypub_routes, 'resolve_remote_post_from_search', fake_resolve)
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    unknown_ap_id = f'https://{instance.domain}/objects/unknown-locally/context'
    activity = inbox_activity(author, activity_type='Move', object=unknown_ap_id,
                              origin=origin_community.ap_profile_id,
                              target=target_community.ap_profile_id)

    dispatch(activity)

    assert resolve_calls == [f'https://{instance.domain}/objects/unknown-locally']
    db.session.expire_all()
    assert db.session.get(Post, post.id).community_id == target_community.id
    assert ActivityPubLog.query.one().result == 'success'


def test_a_move_whose_origin_community_cannot_be_resolved_changes_nothing(app, db_session, monkeypatch):
    """A Move needs both communities. With an origin this server cannot
    resolve, the post must stay where it is and no remote search is attempted
    for it, even though the mover is the post's own author."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, origin_community, target_community, post, author = _seed_move_scenario()
    author.ap_fetched_at = utcnow()
    db.session.commit()
    unknown_origin = 'https://elsewhere.example/c/ghost'

    real_find = activitypub_routes.find_actor_or_create_cached

    def find(actor, *args, **kwargs):
        if actor == unknown_origin:
            return None
        return real_find(actor, *args, **kwargs)

    resolve_calls = []
    monkeypatch.setattr(activitypub_routes, 'find_actor_or_create_cached', find)
    monkeypatch.setattr(activitypub_routes, 'resolve_remote_post_from_search',
                        lambda uri: resolve_calls.append(uri))
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)

    dispatch(inbox_activity(author, activity_type='Move', object=post.ap_id,
                            origin=unknown_origin, target=target_community.ap_profile_id))

    db.session.expire_all()
    assert db.session.get(Post, post.id).community_id == origin_community.id
    assert resolve_calls == []


def test_a_quote_request_delegates_and_logs_success(app, db_session, monkeypatch):
    """`process_quote_boost` is doubled because it sends a signed request."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    instance = make_instance('peer.example')
    actor = make_user(instance, 'alice')
    actor.ap_fetched_at = utcnow()
    db.session.commit()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_quote_boost',
                         lambda *args: calls.append(args))

    activity = inbox_activity(actor, activity_type='QuoteRequest',
                              object='https://peer.example/objects/1',
                              instrument={'id': 'https://peer.example/objects/2'})

    dispatch(activity)

    assert len(calls) == 1
    core_activity_arg, post_ap_arg, their_post_ap_arg = calls[0]
    assert core_activity_arg is activity
    assert post_ap_arg == 'https://peer.example/objects/1'
    assert their_post_ap_arg == 'https://peer.example/objects/2'
    assert ActivityPubLog.query.one().result == 'success'


def test_a_quote_request_with_a_bare_uri_instrument_is_processed(app, db_session, monkeypatch):
    """The string is the quoting post's id."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    instance = make_instance('peer.example')
    actor = make_user(instance, 'alice')
    actor.ap_fetched_at = utcnow()
    db.session.commit()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_quote_boost',
                         lambda *args: calls.append(args))

    activity = inbox_activity(actor, activity_type='QuoteRequest',
                              object='https://peer.example/objects/1',
                              instrument='https://peer.example/objects/2')

    dispatch(activity)

    assert len(calls) == 1
    assert calls[0][2] == 'https://peer.example/objects/2'
    assert ActivityPubLog.query.one().result == 'success'


def test_a_quote_request_without_an_instrument_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    instance = make_instance('peer.example')
    actor = make_user(instance, 'alice')
    actor.ap_fetched_at = utcnow()
    db.session.commit()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_quote_boost',
                         lambda *args: calls.append(args))

    activity = inbox_activity(actor, activity_type='QuoteRequest',
                              object='https://peer.example/objects/1')

    dispatch(activity)

    assert calls == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'QuoteRequest has no instrument id'


def _seed_actor_for_a_raising_dispatch(host='peer.example'):
    """An actor whose Like reaches `process_upvote`, which the tests below make raise inside the dispatcher."""
    make_site()
    instance = make_instance(host)
    actor = make_user(instance, 'alice')
    actor.ap_fetched_at = utcnow()
    db.session.commit()
    return actor


def test_an_exception_inside_the_dispatcher_rolls_back_and_re_raises(app, db_session, monkeypatch):
    """This runs as a Celery task, so swallowing the exception would lose the activity silently."""
    actor = _seed_actor_for_a_raising_dispatch()

    def boom(*args, **kwargs):
        raise ValueError('kaboom from a doubled delegate')

    monkeypatch.setattr(activitypub_routes, 'process_upvote', boom)

    real_get_task_session = activitypub_routes.get_task_session
    rollback_calls = []

    def recording_get_task_session():
        session = real_get_task_session()
        original_rollback = session.rollback

        def tracking_rollback():
            rollback_calls.append(True)
            return original_rollback()

        session.rollback = tracking_rollback
        return session

    monkeypatch.setattr(activitypub_routes, 'get_task_session', recording_get_task_session)

    activity = inbox_activity(actor, activity_type='Like')

    with pytest.raises(ValueError, match='kaboom from a doubled delegate'):
        dispatch(activity)

    assert rollback_calls == [True]


def test_the_session_is_closed_even_when_an_arm_raises(app, db_session, monkeypatch):
    """The `close` of the very session the dispatcher was given is recorded."""
    actor = _seed_actor_for_a_raising_dispatch()

    def boom(*args, **kwargs):
        raise RuntimeError('boom from a doubled delegate')

    monkeypatch.setattr(activitypub_routes, 'process_upvote', boom)

    real_get_task_session = activitypub_routes.get_task_session
    captured = {}

    def recording_get_task_session():
        session = real_get_task_session()
        original_close = session.close
        close_calls = []

        def tracking_close():
            close_calls.append(True)
            return original_close()

        session.close = tracking_close
        captured['session'] = session
        captured['close_calls'] = close_calls
        return session

    monkeypatch.setattr(activitypub_routes, 'get_task_session', recording_get_task_session)

    activity = inbox_activity(actor, activity_type='Like')

    with pytest.raises(RuntimeError, match='boom from a doubled delegate'):
        dispatch(activity)

    assert captured.get('session') is not None
    assert captured['close_calls'] == [True]
