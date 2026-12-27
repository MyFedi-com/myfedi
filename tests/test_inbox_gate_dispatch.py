"""What `shared_inbox` does once a request's signature is accepted: it updates the sender's instance and hands the
activity to `process_inbox_request` or, for an account deleting itself, to `process_delete_request`. Also three
other inbox routes that lead to it: the site's, a user's and a community's.

The last tests cover `replay_inbox_request`, which processes a stored activity again. It is a function of its own: it
checks no signature, pause or duplicate, does not touch the instance, refuses a local actor, and never queues the work.
"""
import pytest

from app import db
from app.activitypub.routes import replay_inbox_request
from app.models import ActivityPubLog
from app.utils import utcnow
from tests.conftest import ld_signed_body, unsigned_but_precheck_clean_headers
from tests.factories import inbox_activity, make_instance, make_site, make_user, signed_inbox_post

pytestmark = pytest.mark.usefixtures('redis_double')


class Recorder:
    """Stands in for `process_inbox_request` or `process_delete_request` and records whether it was called directly or
    through `.delay()`. Celery runs tasks at once in tests, so the two have the same effect and only the call tells them
    apart.
    """

    def __init__(self):
        self.inline = []
        self.delayed = []

    def __call__(self, *args, **kwargs):
        self.inline.append((args, kwargs))

    def delay(self, *args, **kwargs):
        self.delayed.append((args, kwargs))


def test_a_successful_delivery_updates_instance_bookkeeping(app, signing_peer, monkeypatch):
    """Every field starts with the opposite of what it should become, because a new Instance already has the right
    defaults.
    """
    monkeypatch.setitem(app.config, 'DEBUG', True)
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request',
                        lambda *args, **kwargs: None)
    instance = signing_peer.instance
    instance.last_seen = utcnow().replace(year=2000)
    instance.dormant = True
    instance.gone_forever = True
    instance.start_trying_again = utcnow().replace(year=2000)
    instance.failures = 3
    instance.ip_address = 'stale-sentinel'
    db.session.commit()
    before = utcnow()

    with app.test_client() as client:
        response = signed_inbox_post(client, inbox_activity(signing_peer), signing_peer)

    assert response.status_code == 200
    db.session.refresh(instance)
    assert instance.last_seen >= before
    assert instance.dormant is False
    assert instance.gone_forever is False
    assert instance.start_trying_again is None, 'the next dormancy would be taken for the end of this one'
    assert instance.failures == 0
    # the test client's default REMOTE_ADDR
    assert instance.ip_address == '127.0.0.1'


def test_ld_signature_fallback_blanks_a_populated_ip_address(app, signing_peer, monkeypatch, no_network_ld_signing):
    """A request accepted on its LD signature may have been forwarded by another server, so its address is not the
    instance's.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setitem(app.config, 'DEBUG', True)
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request',
                        lambda *args, **kwargs: None)
    signing_peer.instance.ip_address = 'stale-sentinel'
    db.session.commit()

    body_bytes = ld_signed_body(signing_peer)

    with app.test_client() as client:
        response = client.post('/inbox', data=body_bytes,
                               headers=unsigned_but_precheck_clean_headers(body_bytes),
                               content_type='application/activity+json')

    assert response.status_code == 200
    assert set(no_network_ld_signing) == {'https://www.w3.org/ns/activitystreams', 'https://w3id.org/security/v1'}
    db.session.refresh(signing_peer.instance)
    assert signing_peer.instance.ip_address == ''


def _patch_dispatch_recorders(monkeypatch):
    inbox_recorder = Recorder()
    delete_recorder = Recorder()
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request', inbox_recorder)
    monkeypatch.setattr('app.activitypub.routes.process_delete_request', delete_recorder)
    return inbox_recorder, delete_recorder


def test_a_non_delete_activity_dispatches_process_inbox_request_inline_under_debug(app, signing_peer, monkeypatch):
    monkeypatch.setitem(app.config, 'DEBUG', True)
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)

    with app.test_client() as client:
        response = signed_inbox_post(client, inbox_activity(signing_peer), signing_peer)

    assert response.status_code == 200
    assert len(inbox_recorder.inline) == 1
    assert inbox_recorder.delayed == []
    assert delete_recorder.inline == [] and delete_recorder.delayed == []


def test_a_non_delete_activity_dispatches_process_inbox_request_via_delay_when_debug_is_off(app, signing_peer, monkeypatch, no_network_ld_signing):
    """The body is LD-signed because `signed_inbox_post` refuses this server's `.local` host unless DEBUG is on."""
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)
    body_bytes = ld_signed_body(signing_peer)

    with app.test_client() as client:
        response = client.post('/inbox', data=body_bytes,
                               headers=unsigned_but_precheck_clean_headers(body_bytes),
                               content_type='application/activity+json')

    assert response.status_code == 200
    assert len(inbox_recorder.delayed) == 1
    assert inbox_recorder.inline == []
    assert delete_recorder.inline == [] and delete_recorder.delayed == []
    assert set(no_network_ld_signing) == {'https://www.w3.org/ns/activitystreams', 'https://w3id.org/security/v1'}


def test_a_self_delete_of_an_existing_actor_dispatches_process_delete_request_inline_under_debug(app, signing_peer, monkeypatch):
    monkeypatch.setitem(app.config, 'DEBUG', True)
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)
    activity = inbox_activity(signing_peer, activity_type='Delete', object_uri=signing_peer.ap_profile_id)

    with app.test_client() as client:
        response = signed_inbox_post(client, activity, signing_peer)

    assert response.status_code == 200
    assert len(delete_recorder.inline) == 1
    assert delete_recorder.delayed == []
    assert inbox_recorder.inline == [] and inbox_recorder.delayed == []


def test_a_self_delete_of_an_existing_actor_dispatches_process_delete_request_via_delay_when_debug_is_off(app, signing_peer, monkeypatch, no_network_ld_signing):
    """LD-signed, for the reason given at the test above that runs without DEBUG."""
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)
    body_bytes = ld_signed_body(signing_peer, activity_type='Delete', object_uri=signing_peer.ap_profile_id)

    with app.test_client() as client:
        response = client.post('/inbox', data=body_bytes,
                               headers=unsigned_but_precheck_clean_headers(body_bytes),
                               content_type='application/activity+json')

    assert response.status_code == 200
    assert len(delete_recorder.delayed) == 1
    assert delete_recorder.inline == []
    assert inbox_recorder.inline == [] and inbox_recorder.delayed == []
    assert set(no_network_ld_signing) == {'https://www.w3.org/ns/activitystreams', 'https://w3id.org/security/v1'}


def test_site_inbox_alias_dispatches_the_gate(app, signing_peer, monkeypatch):
    monkeypatch.setitem(app.config, 'DEBUG', True)
    dispatched = []
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request',
                        lambda *args, **kwargs: dispatched.append(args))

    with app.test_client() as client:
        response = signed_inbox_post(client, inbox_activity(signing_peer), signing_peer, path='/site_inbox')

    assert response.status_code == 200
    assert len(dispatched) == 1


def test_user_inbox_alias_dispatches_the_gate(app, signing_peer, monkeypatch):
    """The name in the path is not looked up: the actor comes from the body."""
    monkeypatch.setitem(app.config, 'DEBUG', True)
    dispatched = []
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request',
                        lambda *args, **kwargs: dispatched.append(args))

    with app.test_client() as client:
        response = signed_inbox_post(client, inbox_activity(signing_peer), signing_peer, path='/u/alice/inbox')

    assert response.status_code == 200
    assert len(dispatched) == 1


def test_community_inbox_alias_dispatches_the_gate(app, signing_peer, monkeypatch):
    monkeypatch.setitem(app.config, 'DEBUG', True)
    dispatched = []
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request',
                        lambda *args, **kwargs: dispatched.append(args))

    with app.test_client() as client:
        response = signed_inbox_post(client, inbox_activity(signing_peer), signing_peer, path='/c/general/inbox')

    assert response.status_code == 200
    assert len(dispatched) == 1


def test_replay_missing_fields_is_ignored_without_dispatch(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)

    replay_inbox_request({'id': 'https://peer.example/activities/1', 'type': 'Like',
                          'actor': 'https://peer.example/users/alice'})

    assert ActivityPubLog.query.one().exception_message == 'REPLAY: Missing minimum expected fields in JSON'
    assert inbox_recorder.inline == [] and delete_recorder.inline == []


def test_replay_announce_of_a_mastodon_shaped_object_is_ignored(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)
    request_json = {
        'id': 'https://peer.example/activities/1', 'type': 'Announce',
        'actor': 'https://peer.example/users/alice',
        'object': {'id': 'https://peer.example/objects/1', 'type': 'Page'},
    }

    replay_inbox_request(request_json)

    assert ActivityPubLog.query.one().exception_message == 'REPLAY: Intended for Mastodon'
    assert inbox_recorder.inline == [] and delete_recorder.inline == []


def test_replay_announce_of_a_non_mastodon_shaped_object_is_a_failure(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)
    request_json = {
        'id': 'https://peer.example/activities/1', 'type': 'Announce',
        'actor': 'https://peer.example/users/alice',
        'object': {'id': 'https://peer.example/objects/1', 'type': 'Video'},
    }

    replay_inbox_request(request_json)

    assert (ActivityPubLog.query.one().exception_message ==
            'REPLAY: Missing minimum expected fields in JSON Announce object')
    assert inbox_recorder.inline == [] and delete_recorder.inline == []


def test_replay_announce_of_already_present_local_content_is_ignored(app, db_session, monkeypatch):
    """The object has all four required fields; without them it would be refused earlier for that."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)
    local_url = f"https://{app.config['SERVER_NAME']}/u/localuser"
    request_json = {
        'id': 'https://peer.example/activities/1', 'type': 'Announce',
        'actor': 'https://peer.example/users/alice',
        'object': {'id': f'{local_url}/objects/1', 'type': 'Note', 'actor': local_url,
                   'object': f'{local_url}/objects/1'},
    }

    replay_inbox_request(request_json)

    assert (ActivityPubLog.query.one().exception_message ==
            'REPLAY: Activity about local content which is already present')
    assert inbox_recorder.inline == [] and delete_recorder.inline == []


def test_replay_peertube_view_activity_is_ignored(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)
    request_json = {
        'id': 'https://peer.example/activities/1', 'type': 'View',
        'actor': 'https://peer.example/accounts/peertube',
        'object': 'https://peer.example/objects/1',
    }

    replay_inbox_request(request_json)

    assert ActivityPubLog.query.one().exception_message == 'REPLAY: PeerTube View or CacheFile activity'
    assert inbox_recorder.inline == [] and delete_recorder.inline == []


def test_replay_delete_of_an_unknown_account_is_ignored(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)
    ghost = 'https://peer.example/users/ghost'
    request_json = {'id': f'{ghost}/activities/1', 'type': 'Delete', 'actor': ghost, 'object': ghost}

    replay_inbox_request(request_json)

    assert ActivityPubLog.query.one().exception_message == 'REPLAY: Does not exist here'
    assert inbox_recorder.inline == [] and delete_recorder.inline == []


def test_replay_an_unresolvable_actor_is_a_failure(app, db_session, monkeypatch, http_mock):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)
    ghost = 'https://ghost.example/u/nobody'
    http_mock.get(ghost).respond(404)
    request_json = {'id': f'{ghost}/activities/1', 'type': 'Like', 'actor': ghost,
                    'object': f'{ghost}/objects/1'}

    replay_inbox_request(request_json)

    assert ActivityPubLog.query.one().exception_message == f'REPLAY: Actor could not be found 1: {ghost}'
    assert inbox_recorder.inline == [] and delete_recorder.inline == []


def test_replay_refuses_activity_from_a_local_actor(app, db_session, monkeypatch):
    """`make_user` leaves `ap_profile_id` empty for a local user, so it is set here for the actor to be found by its
    URL.
    """
    make_site()
    instance = make_instance(app.config['SERVER_NAME'], software='piefed')
    local_actor = make_user(instance, 'localactor', local=True)
    local_actor.ap_profile_id = f"https://{app.config['SERVER_NAME']}/u/localactor"
    db.session.commit()
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)
    request_json = {
        'id': f'{local_actor.ap_profile_id}/activities/1', 'type': 'Like',
        'actor': local_actor.ap_profile_id, 'object': f'{local_actor.ap_profile_id}/objects/1',
    }

    replay_inbox_request(request_json)

    assert ActivityPubLog.query.one().exception_message == 'REPLAY: ActivityPub activity from a local actor'
    assert inbox_recorder.inline == [] and delete_recorder.inline == []


def test_replay_dispatches_process_delete_request_for_an_existing_actors_self_delete(app, signing_peer, monkeypatch):
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)
    request_json = inbox_activity(signing_peer, activity_type='Delete', object_uri=signing_peer.ap_profile_id)

    replay_inbox_request(request_json)

    assert delete_recorder.inline == [((request_json, True), {})]
    assert delete_recorder.delayed == []
    assert inbox_recorder.inline == [] and inbox_recorder.delayed == []


def test_replay_dispatches_process_inbox_request_for_everything_else(app, signing_peer, monkeypatch):
    inbox_recorder, delete_recorder = _patch_dispatch_recorders(monkeypatch)
    request_json = inbox_activity(signing_peer)

    replay_inbox_request(request_json)

    assert inbox_recorder.inline == [((request_json, True), {})]
    assert inbox_recorder.delayed == []
    assert delete_recorder.inline == [] and delete_recorder.delayed == []
