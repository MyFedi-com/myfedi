"""How the inbox dispatcher finds who sent an activity, before any arm runs, and `dispatch`, which the other dispatcher
tests import.

An Announce, Accept or Reject may come from a community, a feed, a blocklist or a person, looked up in that order.
For any other activity the sender is looked up once: a person goes on to the arms, a community is allowed only a few
activities (NodeBB and a.gup.pe send them), and anything else is refused.

Most tests call the dispatcher directly. The last three send a signed POST to /inbox instead, to show that a real
request reaches the same code. Inside a request `db.session` is not the dispatcher's own session, as it is in a direct
call.
"""
import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.activitypub.routes import process_inbox_request
from app.models import ActivityPubLog, utcnow
from tests.factories import inbox_activity, make_community, make_feed, make_instance, make_site, \
    make_user, signed_inbox_post


def dispatch(activity, store_ap_json=True):
    """Process `activity` now, as the inbox does in debug mode instead of queueing it. Outside a request, so
    `db.session` is the dispatcher's own session while it runs.
    """
    process_inbox_request(activity, store_ap_json)


def test_the_dispatcher_runs_against_seeded_rows_and_its_log_row_is_visible(
        app, db_session, monkeypatch):
    """The log row is written in the dispatcher's own session, so this shows that other tests can rely on reading it."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    instance = make_instance('peer.example')
    actor = make_user(instance, 'alice')

    activity = inbox_activity(actor, activity_type='Announce')
    activity['actor'] = 'https://peer.example/u/nobody'

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == \
        'Actor was not a user, feed or a community'


def test_the_dispatcher_finds_a_seeded_actor_through_its_own_session(
        app, signing_peer, monkeypatch):
    """The actor is stored by the test's session and must be found by the dispatcher's. `process_announce_of_uri` is
    reached only when it is.
    """
    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_announce_of_uri',
                         lambda *args, **kwargs: calls.append((args, kwargs)))

    activity = inbox_activity(signing_peer, activity_type='Announce')

    dispatch(activity)

    assert len(calls) == 1


def test_an_announce_from_a_known_community_resolves_it_as_the_community(
        app, db_session, monkeypatch):
    """The community is compared by id: the dispatcher loads its own copy in another session."""
    make_site()
    instance = make_instance('peer.example')
    make_user(instance, 'community_owner')
    community = make_community(host='peer.example')
    community.ap_fetched_at = utcnow()
    db.session.commit()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_announce_of_uri',
                         lambda *args, **kwargs: calls.append(args))

    activity = inbox_activity(community, activity_type='Announce',
                              object_uri='https://peer.example/objects/1')

    dispatch(activity)

    assert len(calls) == 1
    assert calls[0][1] is not None and calls[0][1].id == community.id


def test_a_bare_uri_announced_by_a_feed_is_passed_on_with_no_community(
        app, db_session, monkeypatch):
    """Only a community is passed on for a bare URI, so None shows that something other than a community was found.
    test_inbox_dispatch_announce.py shows that it was found as a feed.
    """
    make_site()
    instance = make_instance('peer.example')
    feed = make_feed(instance)

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_announce_of_uri',
                         lambda *args, **kwargs: calls.append(args))

    activity = inbox_activity(feed, activity_type='Announce',
                              object_uri='https://peer.example/objects/1')

    dispatch(activity)

    assert len(calls) == 1
    assert calls[0][1] is None


def test_an_announce_from_a_user_falls_through_to_the_user_lookup(
        app, db_session, monkeypatch):
    make_site()
    instance = make_instance('peer.example')
    actor = make_user(instance, 'alice')
    actor.ap_fetched_at = utcnow()
    db.session.commit()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_announce_of_uri',
                         lambda *args, **kwargs: calls.append(args))

    activity = inbox_activity(actor, activity_type='Announce',
                              object_uri='https://peer.example/objects/1')

    dispatch(activity)

    assert len(calls) == 1
    assert calls[0][1] is None


@pytest.mark.parametrize('activity_type', ['Announce', 'Accept', 'Reject'])
def test_an_unknown_actor_refusal_is_logged_as_the_activity_received(
        app, db_session, monkeypatch, activity_type):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    instance = make_instance('peer.example')
    actor = make_user(instance, 'alice')

    activity = inbox_activity(actor, activity_type=activity_type)
    activity['actor'] = 'https://peer.example/u/nobody'

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Actor was not a user, feed or a community'
    assert log.activity_type == activity_type


def _seed_remote_group_community(host='peer.example', name='microblogs'):
    """A remote community that can send activities. `ap_id` is set because without it the community counts as local."""
    make_site()
    instance = make_instance(host)
    make_user(instance, 'community_owner')
    community = make_community(name, host=host)
    community.ap_id = f'{name}@{host}'
    community.ap_fetched_at = utcnow()
    db.session.commit()
    return community


def test_an_ordinary_activity_from_a_known_user_sets_user(app, db_session, monkeypatch):
    make_site()
    instance = make_instance('peer.example')
    actor = make_user(instance, 'alice')
    actor.ap_fetched_at = utcnow()
    db.session.commit()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_upvote',
                         lambda *args, **kwargs: calls.append(args))

    activity = inbox_activity(actor, activity_type='Like')

    dispatch(activity)

    assert len(calls) == 1
    user_arg, store_ap_json_arg, request_json_arg, announced_arg = calls[0]
    assert user_arg is not None and user_arg.id == actor.id
    assert announced_arg is False


@pytest.mark.parametrize('activity_type', ['Add', 'Remove'])
def test_add_from_a_group_actor_is_ignored_as_nodebb_topic_management(
        app, db_session, monkeypatch, activity_type):
    """NodeBB sends these to manage its own topics; they are not changes to our moderators or featured posts."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community = _seed_remote_group_community()

    activity = inbox_activity(community, activity_type=activity_type)

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == 'NodeBB Topic Management'


def test_update_group_from_a_group_actor_is_processed_as_a_community_update(
        app, db_session, monkeypatch):
    community = _seed_remote_group_community()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'refresh_community_profile',
                         lambda *args, **kwargs: calls.append(args))

    activity = inbox_activity(community, activity_type='Update',
                              object={'type': 'Group', 'id': community.ap_profile_id})

    dispatch(activity)

    assert len(calls) == 1
    assert calls[0][0] == community.id


def test_update_orderedcollection_from_a_group_actor_is_ignored(app, db_session, monkeypatch):
    """a.gup.pe sends these to report its follower count."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community = _seed_remote_group_community()

    activity = inbox_activity(community, activity_type='Update',
                              object={'type': 'OrderedCollection'})

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == 'Follower count update from a.gup.pe'


def test_any_other_update_from_a_group_actor_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community = _seed_remote_group_community()

    activity = inbox_activity(community, activity_type='Update',
                              object={'type': 'SomeOtherType'})

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == 'Unexpected Update activity from Group'


def test_an_unexpected_activity_type_from_a_group_actor_is_refused(app, db_session, monkeypatch):
    """A Like is handled when a person sends it, so this refusal is about the sender."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community = _seed_remote_group_community()

    activity = inbox_activity(community, activity_type='Like',
                              object_uri='https://peer.example/post/1')

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Unexpected activity from Group'


def test_an_update_from_a_group_actor_whose_object_is_a_string_containing_type(
        app, db_session, monkeypatch):
    """`'type' in obj` is also True for a string that contains "type", so the check must require a dict."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    community = _seed_remote_group_community()

    activity = inbox_activity(community, activity_type='Update',
                              object='https://peer.example/some-type-of-thing')

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Unexpected activity from Group'


def test_an_activity_from_an_actor_that_is_neither_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    instance = make_instance('peer.example')
    feed = make_feed(instance)

    activity = inbox_activity(feed, activity_type='Like')

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == 'Actor was not a user or a community'


def test_a_dict_actor_without_an_id_key_is_refused(app, db_session, monkeypatch):
    """Discourse sends its actor as a dict, which is read by its id."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    instance = make_instance('peer.example')
    actor = make_user(instance, 'alice')

    activity = inbox_activity(actor, activity_type='Like')
    activity['actor'] = {'type': 'Person'}

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Actor object has no id'


def test_a_signed_like_reaches_the_upvote_arm_through_the_gate(
        app, db_session, signing_peer, redis_double, monkeypatch):
    """Nothing of the signature check is patched. DEBUG makes the inbox process the activity in the request instead of
    queueing it, and lets the signed URI use this server's `.local` host.
    """
    monkeypatch.setitem(app.config, 'DEBUG', True)

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_upvote',
                         lambda *args, **kwargs: calls.append(args))

    activity = inbox_activity(signing_peer, activity_type='Like')

    with app.test_client() as client:
        response = signed_inbox_post(client, activity, signing_peer)

    assert response.status_code == 200
    assert len(calls) == 1
    user_arg, store_ap_json_arg, request_json_arg, announced_arg = calls[0]
    assert user_arg is not None and user_arg.id == signing_peer.id
    assert announced_arg is False


def test_a_signed_announce_reaches_the_unwrap_through_the_gate(
        app, db_session, signing_peer, redis_double, monkeypatch):
    monkeypatch.setitem(app.config, 'DEBUG', True)

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_announce_of_uri',
                         lambda *args, **kwargs: calls.append(args))

    activity = inbox_activity(signing_peer, activity_type='Announce')

    with app.test_client() as client:
        response = signed_inbox_post(client, activity, signing_peer)

    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0][1] is None


def test_the_actor_the_gate_verified_is_the_actor_the_arm_receives(
        app, db_session, signing_peer, redis_double, monkeypatch):
    """The signature check and the dispatcher each look the sender up. Every arm trusts the second lookup, so it must
    give the actor whose signature was verified by the first.
    """
    monkeypatch.setitem(app.config, 'DEBUG', True)

    gate_actor = {}
    real_find_actor_or_create_cached = activitypub_routes.find_actor_or_create_cached

    def _recording_find_actor_or_create_cached(*args, **kwargs):
        result = real_find_actor_or_create_cached(*args, **kwargs)
        gate_actor.setdefault('actor', result)
        return result

    monkeypatch.setattr(activitypub_routes, 'find_actor_or_create_cached',
                         _recording_find_actor_or_create_cached)

    arm_calls = []
    monkeypatch.setattr(activitypub_routes, 'process_upvote',
                         lambda *args, **kwargs: arm_calls.append(args))

    activity = inbox_activity(signing_peer, activity_type='Like')

    with app.test_client() as client:
        response = signed_inbox_post(client, activity, signing_peer)

    assert response.status_code == 200
    assert len(arm_calls) == 1
    arm_user = arm_calls[0][0]

    assert gate_actor['actor'] is not None
    assert arm_user is not None
    assert arm_user.id == gate_actor['actor'].id
