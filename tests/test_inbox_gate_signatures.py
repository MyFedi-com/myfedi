"""How the inbox checks signatures: the HTTP signature first and, if that fails and the body carries a `signature`, the
LD signature.

Requests are signed and verified by the application's own code; neither side is patched. An LD-signed request is posted
without a Signature header, so that the HTTP check fails and the LD check is reached. It still has a correct Digest and
Date, which are checked before.

`no_network_ld_signing` supplies the JSON-LD contexts from bundled copies and returns the list of those asked for. pyld
would otherwise fetch them with `requests`, which `block_outbound_http` does not stop.
"""
import json

import pytest

from app import db
from app.activitypub.signature import HttpSignature, RsaKeys
from app.models import ActivityPubLog, Site
from app.utils import utcnow
from tests.conftest import ld_signed_body, unsigned_but_precheck_clean_headers
from tests.factories import inbox_activity, make_instance, make_site, make_user, signed_inbox_post

pytestmark = pytest.mark.usefixtures('redis_double')


def test_a_genuinely_signed_activity_is_accepted(app, signing_peer, monkeypatch):
    """Checks that the activity was dispatched, because several refusals also answer 200."""
    dispatched = []
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request',
                        lambda *args, **kwargs: dispatched.append(args))
    monkeypatch.setitem(app.config, 'DEBUG', True)

    with app.test_client() as client:
        response = signed_inbox_post(client, inbox_activity(signing_peer), signing_peer)

    assert response.status_code == 200
    assert len(dispatched) == 1


def test_a_signature_verified_against_the_wrong_key_is_refused(app, signing_peer, http_mock, monkeypatch):
    """The actor's stored public key is replaced, so it no longer belongs to the key that signs the request."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setitem(app.config, 'DEBUG', True)
    activity = inbox_activity(signing_peer)
    _wrong_private_key, wrong_public_key = RsaKeys.generate_keypair()
    signing_peer.public_key = wrong_public_key
    db.session.commit()
    http_mock.get(signing_peer.ap_profile_id).respond(404)   # the key refetch finds no newer key

    with app.test_client() as client:
        response = signed_inbox_post(client, activity, signing_peer)

    assert response.status_code == 400
    assert ActivityPubLog.query.one().exception_message == 'Could not verify HTTP signature: Signature mismatch'


def test_a_body_substituted_after_signing_fails_precheck(app, signing_peer, monkeypatch):
    """The other body has all the required fields, or it would be refused earlier for lacking them."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setitem(app.config, 'DEBUG', True)
    activity = inbox_activity(signing_peer)
    substituted_body = json.dumps({'id': 'https://tampered.example/activities/1', 'type': 'Like',
                                   'actor': activity['actor'], 'object': activity['object']}).encode('utf8')

    with app.test_client() as client:
        response = signed_inbox_post(client, activity, signing_peer, body=substituted_body)

    assert response.status_code == 400
    assert ActivityPubLog.query.one().exception_message == 'Precheck failed: Digest is incorrect'


def test_an_invalid_ld_signature_is_refused(app, signing_peer, monkeypatch, no_network_ld_signing):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    wrong_private_key, _wrong_public_key = RsaKeys.generate_keypair()
    body_bytes = ld_signed_body(signing_peer, signing_key=wrong_private_key)

    with app.test_client() as client:
        response = client.post('/inbox', data=body_bytes,
                               headers=unsigned_but_precheck_clean_headers(body_bytes),
                               content_type='application/activity+json')

    assert response.status_code == 400
    assert ActivityPubLog.query.one().exception_message == 'Could not verify LD signature: Signature mismatch'
    assert set(no_network_ld_signing) == {'https://www.w3.org/ns/activitystreams', 'https://w3id.org/security/v1'}


def test_a_refused_ld_signature_is_logged_with_its_signature(app, signing_peer, monkeypatch, no_network_ld_signing):
    """`LDSignature.verify_signature` removes `signature` from the document it is given. The log must still have it, to
    show why verification failed.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    db.session.get(Site, 1).log_activitypub_json = True
    db.session.commit()
    wrong_private_key, _wrong_public_key = RsaKeys.generate_keypair()
    body_bytes = ld_signed_body(signing_peer, signing_key=wrong_private_key)

    with app.test_client() as client:
        response = client.post('/inbox', data=body_bytes,
                               headers=unsigned_but_precheck_clean_headers(body_bytes),
                               content_type='application/activity+json')

    assert response.status_code == 400
    assert json.loads(ActivityPubLog.query.one().activity_json) == json.loads(body_bytes)


def test_a_valid_ld_signature_is_accepted(app, signing_peer, monkeypatch, no_network_ld_signing):
    """No log row shows that nothing was refused on the way. The address is emptied because the request may have been
    forwarded by another server.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setitem(app.config, 'DEBUG', True)
    dispatched = []
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request',
                        lambda *args, **kwargs: dispatched.append(args))
    body_bytes = ld_signed_body(signing_peer)

    with app.test_client() as client:
        response = client.post('/inbox', data=body_bytes,
                               headers=unsigned_but_precheck_clean_headers(body_bytes),
                               content_type='application/activity+json')

    assert response.status_code == 200
    assert len(dispatched) == 1
    assert ActivityPubLog.query.count() == 0
    assert signing_peer.instance.ip_address == ''
    assert set(no_network_ld_signing) == {'https://www.w3.org/ns/activitystreams', 'https://w3id.org/security/v1'}


def test_an_unsigned_fediseer_chat_message_is_refused(app, db_session, monkeypatch):
    """Fediseer has no exemption. With one, anybody could send our users private messages in its name."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    dispatched = []
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request',
                        lambda *args, **kwargs: dispatched.append(args))
    make_site()
    instance = make_instance('fediseer.com')
    fediseer = make_user(instance, 'fediseer', with_keys=True)
    fediseer.ap_profile_id = 'https://fediseer.com/api/v1/user/fediseer'
    fediseer.ap_public_url = fediseer.ap_profile_id
    fediseer.ap_inbox_url = f'{fediseer.ap_profile_id}/inbox'
    fediseer.ap_fetched_at = utcnow()
    db.session.commit()
    activity = inbox_activity(fediseer, activity_type='Create',
                              object={'id': f'{fediseer.ap_profile_id}/objects/1', 'type': 'ChatMessage'})
    body_bytes = json.dumps(activity).encode('utf8')

    with app.test_client() as client:
        response = client.post('/inbox', data=body_bytes,
                               headers=unsigned_but_precheck_clean_headers(body_bytes),
                               content_type='application/activity+json')

    assert response.status_code == 400
    assert dispatched == []
    assert ActivityPubLog.query.one().exception_message == \
        'Could not verify HTTP signature: No signature header present'


def test_an_unsigned_chat_message_from_a_non_fediseer_actor_is_refused(app, signing_peer, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    activity = inbox_activity(signing_peer, activity_type='Create',
                              object={'id': f'{signing_peer.ap_profile_id}/objects/1', 'type': 'ChatMessage'})
    body_bytes = json.dumps(activity).encode('utf8')

    with app.test_client() as client:
        response = client.post('/inbox', data=body_bytes,
                               headers=unsigned_but_precheck_clean_headers(body_bytes),
                               content_type='application/activity+json')

    assert response.status_code == 400
    assert ActivityPubLog.query.one().exception_message == 'Could not verify HTTP signature: No signature header present'


def test_an_ld_signature_naming_an_unknown_context_is_refused_without_a_fetch(app, signing_peer, monkeypatch,
                                                                             no_network_ld_signing):
    """A context names a URL to load, so fetching an unknown one would let a sender make this server call an internal
    address.
    """
    import requests
    from pyld import jsonld
    from app.activitypub.ld_contexts import ld_document_loader

    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    dispatched = []
    monkeypatch.setattr('app.activitypub.routes.process_inbox_request',
                        lambda *args, **kwargs: dispatched.append(args))
    activity = json.loads(ld_signed_body(signing_peer))
    activity['@context'].append('http://169.254.169.254/latest/meta-data/')
    body_bytes = json.dumps(activity).encode('utf8')

    # Signing needed the fixture's static loader; verifying uses production's.
    jsonld.set_document_loader(ld_document_loader)
    attempted = []

    def _record(self, method, url, *args, **kwargs):
        attempted.append(url)
        raise requests.exceptions.ConnectionError('network is off in this test')

    monkeypatch.setattr(requests.Session, 'request', _record)

    with app.test_client() as client:
        response = client.post('/inbox', data=body_bytes,
                               headers=unsigned_but_precheck_clean_headers(body_bytes),
                               content_type='application/activity+json')

    assert response.status_code == 400
    assert attempted == []
    assert dispatched == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert '169.254.169.254' in log.exception_message
