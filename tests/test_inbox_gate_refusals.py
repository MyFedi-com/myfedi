"""What `shared_inbox` refuses before it checks a signature: an unreadable body, missing fields, a paused site, an actor
that is not on the allowlist, a duplicate, and an actor it cannot find.

Most requests here are unsigned, which also shows that the refusal comes before the signature check. Many refusals
answer the same 200 or 400, so the tests compare the logged message. `redis_double` is needed throughout because the
pause switch is read from Redis right after the body.

The inbox's `except BlockingIOError` has no test: Werkzeug turns such an error into a BadRequest while reading the body.
"""
import json
import uuid

import pytest

from app import db
from app.constants import ALLOWLIST_STRONG
from app.models import ActivityPubLog, Site
from tests.conftest import unsigned_but_precheck_clean_headers
from tests.factories import inbox_activity, signed_inbox_post

pytestmark = pytest.mark.usefixtures('redis_double')


def test_an_unparseable_body_is_refused(app, site, monkeypatch):
    """Without our handler Flask would answer 400 too, so the log row is what shows that it ran."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)

    with app.test_client() as client:
        response = client.post('/inbox', data='{not json',
                               content_type='application/json')

    assert response.status_code == 400
    assert ActivityPubLog.query.one().exception_message.startswith('Unable to parse json body: ')


def test_a_json_null_body_is_refused(app, site, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)

    with app.test_client() as client:
        response = client.post('/inbox', data='null',
                               content_type='application/json')

    assert response.status_code == 400
    assert ActivityPubLog.query.one().exception_message.startswith('Empty JSON body')


def test_a_paused_instance_returns_429(app, site, redis_double):
    redis_double.set('pause_federation', '1')

    with app.test_client() as client:
        response = client.post('/inbox', data='{"a": 1}',
                               content_type='application/json')

    assert response.status_code == 429


def test_a_closed_instance_returns_410(app, site, redis_double):
    redis_double.set('pause_federation', '666')

    with app.test_client() as client:
        response = client.post('/inbox', data='{"a": 1}',
                               content_type='application/json')

    assert response.status_code == 410


@pytest.mark.parametrize('missing', ['id', 'type', 'actor', 'object'])
def test_a_missing_minimum_field_is_refused(app, signing_peer, monkeypatch, missing):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    activity = inbox_activity(signing_peer)
    del activity[missing]

    with app.test_client() as client:
        response = client.post('/inbox', json=activity)

    assert response.status_code == 200
    assert ActivityPubLog.query.one().exception_message == 'Missing minimum expected fields in JSON'


@pytest.mark.parametrize('body', [['id', 'type', 'actor', 'object'], 'id type actor object'])
def test_a_body_that_is_not_an_object_is_refused(app, site, monkeypatch, body):
    """`'id' in body` is also true of a list or a string that contains it, so the type must be checked as well."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)

    with app.test_client() as client:
        response = client.post('/inbox', json=body)

    assert response.status_code == 200
    assert ActivityPubLog.query.one().exception_message == 'Missing minimum expected fields in JSON'


@pytest.mark.parametrize('object_type, expected_message', [
    ('Page', 'Intended for Mastodon'),
    ('Note', 'Intended for Mastodon'),
    ('Like', 'Missing minimum expected fields in JSON Announce object'),
])
def test_an_announce_of_a_fieldless_object_is_refused(app, signing_peer, monkeypatch,
                                                       object_type, expected_message):
    """Mastodon's boosts have this shape for a Page or a Note, so those are not logged as failures."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    activity = inbox_activity(signing_peer, activity_type='Announce', object={'type': object_type})

    with app.test_client() as client:
        response = client.post('/inbox', json=activity)

    assert response.status_code == 200
    assert ActivityPubLog.query.one().exception_message == expected_message


def test_an_announce_of_local_content_is_dropped(app, signing_peer, monkeypatch):
    """The object has all four required fields; without them it would be refused earlier for that."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    local_actor = f"https://{app.config['SERVER_NAME']}/u/localuser"
    local_object = {'id': 'https://remote.example/objects/1', 'type': 'Note',
                    'actor': local_actor, 'object': 'https://remote.example/objects/1'}
    activity = inbox_activity(signing_peer, activity_type='Announce', object=local_object)

    with app.test_client() as client:
        response = client.post('/inbox', json=activity)

    assert response.status_code == 200
    assert ActivityPubLog.query.one().exception_message == 'Activity about local content which is already present'


def test_an_announce_of_an_ordered_collection_with_no_id_is_refused(app, signing_peer, monkeypatch):
    """A collection needs no actor or object, but its id is still read."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    activity = inbox_activity(signing_peer, activity_type='Announce', object={'type': 'OrderedCollection'})

    with app.test_client() as client:
        response = client.post('/inbox', json=activity)

    assert response.status_code == 200
    assert ActivityPubLog.query.one().exception_message == 'Missing minimum expected fields in JSON Announce object'


def test_a_disallowed_actor_is_refused_under_strong_allowlist(app, signing_peer, monkeypatch):
    """Nothing is logged for this refusal. No test data puts peer.example on the allowlist."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    site = db.session.get(Site, 1)
    site.allowlist_mode = ALLOWLIST_STRONG
    db.session.commit()
    activity = inbox_activity(signing_peer)

    with app.test_client() as client:
        response = client.post('/inbox', json=activity)

    assert response.status_code == 403
    assert ActivityPubLog.query.count() == 0


@pytest.mark.parametrize('actor', ['https://[peer.example/u/alice', 'https://peer.example:99999/u/alice'])
def test_an_unparseable_actor_is_refused_under_strong_allowlist(app, signing_peer, monkeypatch, actor):
    """furl raises ValueError for these. An actor whose host cannot be read is not on the allowlist."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    site = db.session.get(Site, 1)
    site.allowlist_mode = ALLOWLIST_STRONG
    db.session.commit()
    activity = inbox_activity(signing_peer)
    activity['actor'] = actor

    with app.test_client() as client:
        response = client.post('/inbox', json=activity)

    assert response.status_code == 403
    assert ActivityPubLog.query.count() == 0


def test_a_dict_shaped_actor_is_refused_under_strong_allowlist(app, signing_peer, monkeypatch):
    """An actor may be sent as a dict with an id, and is resolved from it later. The allowlist check reads no host from
    a dict, and must take that as not allowed or the dict would get past it.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setitem(app.config, 'DEBUG', True)
    dispatched = []
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request',
                        lambda *args, **kwargs: dispatched.append(args))
    site = db.session.get(Site, 1)
    site.allowlist_mode = ALLOWLIST_STRONG
    db.session.commit()
    activity = inbox_activity(signing_peer)
    activity['actor'] = {'id': signing_peer.ap_profile_id}

    with app.test_client() as client:
        response = signed_inbox_post(client, activity, signing_peer)

    assert response.status_code == 403
    assert len(dispatched) == 0
    assert ActivityPubLog.query.count() == 0


def test_a_repeated_activity_is_suppressed(app, signing_peer, monkeypatch, redis_double):
    """Both requests are signed, so the second is refused only because its id was seen before."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setitem(app.config, 'DEBUG', True)
    dispatched = []
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request',
                        lambda *args, **kwargs: dispatched.append(args))
    # a Create, because a duplicate Follow or vote goes on to its signature check
    activity = inbox_activity(signing_peer, activity_type='Create')

    with app.test_client() as client:
        first = signed_inbox_post(client, activity, signing_peer)
        second = signed_inbox_post(client, activity, signing_peer)

    assert first.status_code == 200 and second.status_code == 200
    assert len(dispatched) == 1
    assert 'Already aware of this activity (before any signature check)' in [
        row.exception_message for row in ActivityPubLog.query.all()]


def test_a_peertube_view_activity_is_dropped(app, signing_peer, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    activity = inbox_activity(signing_peer)
    activity['actor'] = 'https://peer.example/accounts/peertube'

    with app.test_client() as client:
        response = client.post('/inbox', json=activity)

    assert response.status_code == 200
    assert ActivityPubLog.query.one().exception_message == 'PeerTube View or CacheFile activity'


def test_a_tampered_body_fails_precheck(app, signing_peer, monkeypatch):
    """The precheck compares the Digest header with the body that arrived, and does not read the signature."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setitem(app.config, 'DEBUG', True)
    activity = inbox_activity(signing_peer)
    tampered_body = json.dumps({**activity, '@context': 'https://www.w3.org/ns/activitystreams',
                                'tamper': 'not what was signed'}).encode('utf8')

    with app.test_client() as client:
        response = signed_inbox_post(client, activity, signing_peer, body=tampered_body)

    assert response.status_code == 400
    assert ActivityPubLog.query.one().exception_message == 'Precheck failed: Digest is incorrect'


def test_a_delete_of_an_unknown_account_needs_no_signature(app, site, monkeypatch):
    """The request has a correct Digest and Date but no signature: nobody here is affected, so there is nothing to
    verify.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    dispatched = []
    monkeypatch.setattr('app.activitypub.routes.process_delete_request',
                        lambda *args, **kwargs: dispatched.append(args))
    ghost = 'https://ghost.example/u/nobody'
    activity = {'id': f'{ghost}/activities/{uuid.uuid4().hex}', 'type': 'Delete',
                'actor': ghost, 'object': ghost}
    body_bytes = json.dumps(activity).encode('utf8')

    with app.test_client() as client:
        response = client.post('/inbox', data=body_bytes,
                               headers=unsigned_but_precheck_clean_headers(body_bytes),
                               content_type='application/activity+json')

    assert response.status_code == 200
    assert ActivityPubLog.query.one().exception_message == 'Does not exist here'
    assert dispatched == []


def test_an_unresolvable_actor_is_refused(app, signing_peer, monkeypatch, http_mock):
    """The request is signed by somebody else, which does not matter: the actor is looked up before the signature is
    checked.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setitem(app.config, 'DEBUG', True)
    dispatched = []
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request',
                        lambda *args, **kwargs: dispatched.append(args))
    ghost = 'https://ghost.example/u/nobody'
    http_mock.get(ghost).respond(404)
    activity = {'id': f'{ghost}/activities/{uuid.uuid4().hex}', 'type': 'Like',
                'actor': ghost, 'object': f'{ghost}/objects/1'}

    with app.test_client() as client:
        response = signed_inbox_post(client, activity, signing_peer)

    assert response.status_code == 200
    assert ActivityPubLog.query.one().exception_message == (
        f'Actor could not be found 1 - : {ghost}, actor object: None')
    assert dispatched == []
