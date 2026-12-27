"""A malformed passkey credential is a bad request (400), at registration and at login.

py_webauthn raises on anything that is not a credential, and that must not become a 500. The login endpoint refuses it
before it looks at any account, so the answer names no one.
"""
import pytest

from app import db
from tests.factories import make_instance, make_user
from tests.test_admin_site_profile import login

pytestmark = pytest.mark.usefixtures('site')

MALFORMED = [None, 5, 'not json', '[]', [], {}, {'id': 'x'},
             {'id': 'x', 'rawId': '!!', 'type': 'public-key', 'response': {}},
             {'id': 'eA', 'rawId': 'eA', 'type': 'public-key',
              'response': {'clientDataJSON': 5, 'attestationObject': [], 'authenticatorData': None, 'signature': {}}}]
IDS = ['null', 'number', 'text', 'json-list-text', 'list', 'empty', 'id-only', 'bad-rawid', 'bad-fields']


@pytest.mark.parametrize('credential', MALFORMED, ids=IDS)
def test_registering_a_malformed_credential_is_a_bad_request(app, db_session, credential):
    user = make_user(make_instance('test.piefed.local', software='piefed'), 'passkeyfuzz', local=True)
    user.verified = True
    db.session.commit()
    client = app.test_client()
    login(client, user)
    response = client.post('/user/passkeys/registration/verification', json={'response': credential, 'device': 'x'})
    assert response.status_code == 400


def test_a_device_name_that_is_not_text_is_a_bad_request(app, db_session):
    user = make_user(make_instance('test.piefed.local', software='piefed'), 'passkeydevice', local=True)
    user.verified = True
    db.session.commit()
    client = app.test_client()
    login(client, user)
    response = client.post('/user/passkeys/registration/verification', json={'response': {}, 'device': 12345})
    assert response.status_code == 400


@pytest.mark.parametrize('credential', MALFORMED, ids=IDS)
def test_logging_in_with_a_malformed_credential_is_a_bad_request(app, db_session, credential):
    response = app.test_client().post('/auth/passkeys/login_verification',
                                      json={'username': 'nobody', 'redirect': '/', 'response': credential})
    assert response.status_code == 400
