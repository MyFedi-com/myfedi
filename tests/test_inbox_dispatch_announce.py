"""How the inbox dispatcher unwraps an Announce: a bare URI, a list or an OrderedCollection as its object, the lookup of
the inner activity's actor, and the inner activity passed on to the arm for its type.

The announcing actor is a Community in most tests, and a Feed where the lookup of the inner actor must be skipped. The
list tests let the dispatcher call itself for real.
"""
import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.activitypub import util as activitypub_util
from app.models import ActivityPubLog, Community, utcnow
from tests.factories import inbox_activity, make_community, make_feed, make_instance, make_site, \
    make_user
from tests.test_inbox_dispatch_preamble import dispatch


def _seed_announcing_community(host='peer.example'):
    """A Community that can announce, and its instance, so a test can add inner actors on the same host. `ap_fetched_at`
    is set so that looking the community up does not refresh it over HTTP.
    """
    make_site()
    instance = make_instance(host)
    make_user(instance, 'community_owner')
    community = make_community(host=host)
    community.ap_fetched_at = utcnow()
    db.session.commit()
    return instance, community


def _seed_announcing_feed(host='peer.example'):
    """A Feed that can announce, and its instance."""
    make_site()
    instance = make_instance(host)
    feed = make_feed(instance)
    return instance, feed


def test_an_announce_of_a_bare_uri_delegates_to_process_announce_of_uri(
        app, db_session, monkeypatch):
    """process_announce_of_uri logs its own outcome, so the call and its arguments are asserted, not a log row."""
    instance, community = _seed_announcing_community()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_announce_of_uri',
                         lambda *args: calls.append(args))

    activity = inbox_activity(community, activity_type='Announce',
                              object_uri='https://peer.example/objects/1')

    dispatch(activity, store_ap_json=True)

    assert len(calls) == 1
    request_json_arg, community_arg, id_arg, store_ap_json_arg = calls[0]
    assert request_json_arg is activity
    assert community_arg is not None and community_arg.id == community.id
    assert id_arg == activity['id']
    assert store_ap_json_arg is True


def test_an_announce_of_a_list_processes_every_element(app, db_session, monkeypatch):
    """Each element names a different banned actor, so two log rows, each naming its own actor, prove that both elements
    were processed. A banned actor is refused from the database, with no HTTP fetch, and logs the same message as an
    unknown one because the lookup returns None for both.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()
    bob = make_user(instance, 'bob')
    bob.banned = True
    bob.ap_fetched_at = utcnow()
    carol = make_user(instance, 'carol')
    carol.banned = True
    carol.ap_fetched_at = utcnow()
    db.session.commit()

    activity = inbox_activity(community, activity_type='Announce',
                              object=[{'id': 'https://peer.example/activities/like/1', 'actor': bob.ap_profile_id},
                                      {'id': 'https://peer.example/activities/like/2', 'actor': carol.ap_profile_id}])

    dispatch(activity)

    logs = ActivityPubLog.query.all()
    assert len(logs) == 2
    messages = {log.exception_message for log in logs}
    assert messages == {
        'Blocked or unfound user for Announce object actor ' + bob.ap_profile_id,
        'Blocked or unfound user for Announce object actor ' + carol.ap_profile_id}


def test_an_announce_of_an_ordered_collection_processes_every_item(
        app, db_session, monkeypatch):
    """As the list test above, over `orderedItems`."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()
    bob = make_user(instance, 'bob')
    bob.banned = True
    bob.ap_fetched_at = utcnow()
    carol = make_user(instance, 'carol')
    carol.banned = True
    carol.ap_fetched_at = utcnow()
    db.session.commit()

    activity = inbox_activity(
        community, activity_type='Announce',
        object={'type': 'OrderedCollection',
                'orderedItems': [{'id': 'https://peer.example/activities/like/3', 'actor': bob.ap_profile_id},
                                 {'id': 'https://peer.example/activities/like/4', 'actor': carol.ap_profile_id}]})

    dispatch(activity)

    logs = ActivityPubLog.query.all()
    assert len(logs) == 2
    messages = {log.exception_message for log in logs}
    assert messages == {
        'Blocked or unfound user for Announce object actor ' + bob.ap_profile_id,
        'Blocked or unfound user for Announce object actor ' + carol.ap_profile_id}


@pytest.mark.parametrize('nested', [[{}], {'type': 'OrderedCollection', 'orderedItems': [{}]},
                                    {'type': 'Collection', 'items': [{}]}])
@pytest.mark.parametrize('shape', ['list', 'OrderedCollection'])
def test_an_announced_list_with_a_nested_list_or_collection_is_refused(
        app, db_session, monkeypatch, nested, shape):
    """Nesting would recurse with no depth limit, so the whole list is refused before any element is processed. The
    sibling `{}` would otherwise log its own 'no actor' refusal.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()
    objects = [{}, nested]
    obj = objects if shape == 'list' else {'type': 'OrderedCollection', 'orderedItems': objects}

    dispatch(inbox_activity(community, activity_type='Announce', object=obj))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Announced list contains a nested list or collection'


@pytest.mark.parametrize('shape', ['list', 'OrderedCollection'])
def test_an_announced_list_processes_at_most_100_objects(app, db_session, monkeypatch, shape):
    """Each `{}` logs its own 'no actor' refusal, which counts the elements processed."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()
    objects = [{} for _ in range(101)]
    obj = objects if shape == 'list' else {'type': 'OrderedCollection', 'orderedItems': objects}

    dispatch(inbox_activity(community, activity_type='Announce', object=obj))

    assert ActivityPubLog.query.filter_by(exception_message='Announce object has no actor').count() == 100
    excess = ActivityPubLog.query.filter(ActivityPubLog.exception_message.like('Announced list has%')).one()
    assert excess.result == 'ignored'
    assert excess.exception_message == 'Announced list has 101 objects; only the first 100 were processed'


def test_an_ordered_collection_without_ordered_items_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()

    activity = inbox_activity(community, activity_type='Announce',
                              object={'type': 'OrderedCollection'})

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Announced OrderedCollection has no orderedItems list'


def test_an_announce_whose_inner_object_has_no_actor_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()

    activity = inbox_activity(community, activity_type='Announce', object={})

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Announce object has no actor'


@pytest.mark.parametrize('missing', ['id', 'type'])
def test_an_announce_whose_inner_activity_has_no_id_or_type_is_refused(
        app, db_session, monkeypatch, missing):
    """The gate checks only the outer activity, and every arm reads the inner one's id and type, so the unwrap refuses
    an inner activity that lacks either before any arm runs.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()
    bob = make_user(instance, 'bob')
    bob.ap_fetched_at = utcnow()
    db.session.commit()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_chat', lambda *args: calls.append(args))

    inner = {'id': 'https://peer.example/activities/create/1', 'type': 'Create',
             'actor': bob.ap_profile_id,
             'object': {'id': 'https://peer.example/chat/1', 'type': 'ChatMessage',
                        'attributedTo': bob.ap_profile_id, 'content': 'hi'}}
    del inner[missing]
    activity = inbox_activity(community, activity_type='Announce', object=inner)

    dispatch(activity)

    assert calls == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Announce object has no id or type'


def test_an_announce_whose_inner_actor_is_banned_is_refused(app, db_session, monkeypatch):
    """The actor lookup caches an actor's id, so an actor banned just after being cached is still found by it. The cache
    hit must apply the same ban check as an uncached lookup.

    The test suite has no real cache, so the cached entry is simulated by patching `_find_actor_id_cached` for this one
    URL.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()
    banned_user = make_user(instance, 'bob')
    banned_user.ap_fetched_at = utcnow()
    db.session.commit()
    user_id = banned_user.id
    user_url = banned_user.ap_profile_id

    real_find_actor_id_cached = activitypub_util._find_actor_id_cached

    def stale_cache_hit(actor_url, community_only, feed_only):
        if actor_url == user_url and not community_only and not feed_only:
            return (user_id, 'User')
        return real_find_actor_id_cached(actor_url, community_only, feed_only)

    monkeypatch.setattr(activitypub_util, '_find_actor_id_cached', stale_cache_hit)

    banned_user.banned = True
    db.session.commit()

    activity = inbox_activity(community, activity_type='Announce',
                              object={'id': 'https://peer.example/activities/like/5', 'actor': user_url})

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == \
        f'Blocked or unfound user for Announce object actor {user_url}'


def test_an_announce_whose_inner_actor_resolves_to_a_banned_user_is_refused(app, db_session, monkeypatch):
    """The lookup already declines a banned user, so the dispatcher's own ban check is only a backstop. Doubling the
    lookup to return one is the only way to reach it.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()
    banned_user = make_user(instance, 'bob')
    banned_user.ap_fetched_at = utcnow()
    banned_user.banned = True
    db.session.commit()
    user_url = banned_user.ap_profile_id
    banned_id = banned_user.id

    real_find = activitypub_routes.find_actor_or_create_cached

    def find(actor, *args, **kwargs):
        if actor == user_url:
            return db.session.get(type(banned_user), banned_id)
        return real_find(actor, *args, **kwargs)

    monkeypatch.setattr(activitypub_routes, 'find_actor_or_create_cached', find)

    dispatch(inbox_activity(community, activity_type='Announce',
                            object={'id': 'https://peer.example/activities/like/6', 'actor': user_url}))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == f'{banned_user.ap_id} is banned'


def test_an_announce_whose_inner_actor_is_unfound_is_refused(
        app, db_session, http_mock, monkeypatch):
    """No row exists for the inner actor, so the lookup tries to fetch it, and the 404 leaves nothing to act for."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()

    ghost_url = 'https://peer.example/u/ghost'
    http_mock.get(ghost_url).respond(404)

    activity = inbox_activity(community, activity_type='Announce',
                              object={'id': 'https://peer.example/activities/like/7', 'actor': ghost_url})

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == \
        'Blocked or unfound user for Announce object actor ' + ghost_url


def test_an_announce_whose_inner_actor_is_a_community_is_refused(
        app, db_session, monkeypatch):
    """The lookup of the inner actor is not limited to users, so it can return a Community. Only a User may act."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()
    inner_community = make_community(name='innerclub', host='peer.example')
    inner_community.ap_fetched_at = utcnow()
    db.session.commit()

    assert isinstance(inner_community, Community)

    activity = inbox_activity(community, activity_type='Announce',
                              object={'id': 'https://peer.example/activities/like/8',
                                      'actor': inner_community.ap_profile_id})

    dispatch(activity)

    assert ActivityPubLog.query.one().exception_message == \
        'Blocked or unfound user for Announce object actor ' + inner_community.ap_profile_id


def test_an_announce_from_a_feed_skips_the_inner_actor_walk(
        app, db_session, monkeypatch):
    """A feed's Announce looks up no inner actor. The inner actor here is banned, so a refusal that names the feed
    instead of the ban proves the lookup did not run.

    A Like needs a user or a community, and a feed's Announce has neither, so it is refused before process_upvote.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, feed = _seed_announcing_feed()
    banned_user = make_user(instance, 'bob')
    banned_user.banned = True
    banned_user.ap_fetched_at = utcnow()
    db.session.commit()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_upvote',
                         lambda *args: calls.append(args))

    activity = inbox_activity(feed, activity_type='Announce',
                              object={'id': 'https://peer.example/activities/like/1',
                                      'actor': banned_user.ap_profile_id, 'type': 'Like'})

    dispatch(activity)

    assert calls == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Like announced by a feed has no user or community'


def test_an_announce_sets_core_activity_to_the_inner_object(app, db_session, monkeypatch):
    """The arms choose on the inner activity's type, so an announced Like must reach process_upvote. That function still
    receives the outer activity, with `announced` True.
    """
    instance, community = _seed_announcing_community()
    inner_actor = make_user(instance, 'inner_liker')
    inner_actor.ap_fetched_at = utcnow()
    db.session.commit()

    calls = []
    monkeypatch.setattr(activitypub_routes, 'process_upvote',
                         lambda *args, community: calls.append((*args, community)))

    activity = inbox_activity(
        community, activity_type='Announce',
        object={'actor': inner_actor.ap_profile_id, 'type': 'Like',
                'id': 'https://peer.example/activities/like-1',
                'object': 'https://peer.example/objects/1'})

    dispatch(activity)

    assert len(calls) == 1
    user_arg, store_ap_json_arg, request_json_arg, announced_arg, community_arg = calls[0]
    assert user_arg is not None and user_arg.id == inner_actor.id
    assert announced_arg is True
    assert community_arg.id == community.id
    assert request_json_arg is activity
