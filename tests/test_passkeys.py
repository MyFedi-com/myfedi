"""Passkey (WebAuthn) login and registration: app/auth/passkeys.py and app/user/passkeys.py.

The webauthn library is patched, because a real assertion needs an authenticator and its signing key. The tests cover
what the app does with the library's answer. For the security checks they assert the arguments passed to the library,
since a patched library accepts a wrong host or challenge.
"""
import base64
import importlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import text
from webauthn.helpers.exceptions import (InvalidAuthenticationResponse,
                                         InvalidRegistrationResponse)

from app import cache, db
from app.models import Passkey, Site, utcnow
from tests.cache_doubles import calls_for, get_for
from tests.factories import make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


def _seed():
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    alice = make_user(instance, 'alice', local=True)
    alice.email = 'alice@example.com'
    db.session.commit()
    return instance, alice


def _passkey(user, device='phone', counter=0, passkey_id='aGVsbG8='):
    """A stored passkey. `passkey_id` must be base64, because `allowed_credentials` decodes it."""
    passkey = Passkey(user_id=user.id, passkey_id=passkey_id, public_key=b'rawkey',
                      device=device, counter=counter)
    db.session.add(passkey)
    db.session.commit()
    return passkey


def authenticated(new_sign_count=0):
    """What a patched `verify_authentication_response` returns. The login stores its `new_sign_count`."""
    return SimpleNamespace(new_sign_count=new_sign_count)


def login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def csrf(app, client):
    """Put a CSRF token in the client's session and return it. The delete route checks CSRF. The two registration
    endpoints do not (`login_required(csrf=False)`).
    """
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as sess:
        sess['csrf_token'] = raw
    return token


def test_a_user_with_no_passkeys_is_told_what_anyone_is_told(app, db_session):
    """An account with no passkeys gets the message an unknown name and a failed passkey get, so the answer does not
    show that the account exists.
    """
    instance, alice = _seed()
    client = app.test_client()

    # The credential is parsed before the user is looked up, and an empty one is refused, so every test here about
    # what comes after patches the parser.
    with patch('app.auth.passkeys.parse_authentication_credential_json',
               return_value='CRED'):
        response = client.post('/auth/passkeys/login_verification',
                               json={'username': 'alice', 'redirect': '/',
                                     'response': {}})

    assert response.get_json() == {'verified': False,
                                   'message': 'No valid passkeys found for alice'}


def test_a_user_whose_passkeys_all_fail_is_told_none_are_valid(app, db_session):
    instance, alice = _seed()
    _passkey(alice)
    client = app.test_client()

    with patch('app.auth.passkeys.parse_authentication_credential_json',
               return_value='CRED'):
        with patch('app.auth.passkeys.verify_authentication_response',
                   side_effect=InvalidAuthenticationResponse('nope')):
            response = client.post('/auth/passkeys/login_verification',
                                   json={'username': 'alice', 'redirect': '/',
                                         'response': {}})

    assert response.get_json() == {'verified': False,
                                   'message': 'No valid passkeys found for alice'}


def test_the_stored_signature_counter_is_checked_and_updated(app, db_session):
    """WebAuthn detects a cloned authenticator by a count that does not go up. The login must pass the stored count to
    the library and keep the count the authenticator reports.
    """
    instance, alice = _seed()
    _passkey(alice, counter=41)
    client = app.test_client()

    with patch('app.auth.passkeys.parse_authentication_credential_json',
               return_value='CRED'):
        with patch('app.auth.passkeys.verify_authentication_response',
                   return_value=authenticated(57)) as verify:
            response = client.post('/auth/passkeys/login_verification',
                                   json={'username': 'alice', 'redirect': '/', 'response': {}})

    assert response.get_json()['verified'] is True
    assert verify.call_args.kwargs['credential_current_sign_count'] == 41
    db.session.expire_all()
    assert Passkey.query.filter_by(user_id=alice.id).first().counter == 57


def test_a_regressed_signature_counter_is_refused(app, db_session):
    """The library refuses a count that did not advance. The login fails like any other, and the stored count is left
    alone.
    """
    instance, alice = _seed()
    _passkey(alice, counter=41)
    client = app.test_client()

    with patch('app.auth.passkeys.parse_authentication_credential_json',
               return_value='CRED'):
        with patch('app.auth.passkeys.verify_authentication_response',
                   side_effect=InvalidAuthenticationResponse('count 3 not greater than 41')):
            response = client.post('/auth/passkeys/login_verification',
                                   json={'username': 'alice', 'redirect': '/', 'response': {}})

    assert response.get_json()['verified'] is False
    db.session.expire_all()
    assert Passkey.query.filter_by(user_id=alice.id).first().counter == 41


def test_the_migration_resets_every_invented_counter(app, db_session):
    """The old counts were made up by the app, not reported by an authenticator. A synced passkey always reports 0, so
    a made-up count would lock it out.
    """
    instance, alice = _seed()
    _passkey(alice, counter=41)
    _passkey(alice, counter=3, passkey_id='d29ybGQ=')
    migration = importlib.import_module('migrations.versions.9c3e5a1d7b20_passkey_counter_reset')

    with patch.object(migration.op, 'execute', side_effect=lambda sql: db.session.execute(text(sql))):
        migration.upgrade()
    db.session.commit()

    assert [p.counter for p in Passkey.query.filter_by(user_id=alice.id)] == [0, 0]


def test_a_successful_login_stamps_the_passkey_as_used(app, db_session):
    """The passkey list shows its owner when each one was last used."""
    instance, alice = _seed()
    passkey = _passkey(alice)
    passkey.used = utcnow().replace(year=2020)
    db.session.commit()
    client = app.test_client()

    with patch('app.auth.passkeys.parse_authentication_credential_json',
               return_value='CRED'):
        with patch('app.auth.passkeys.verify_authentication_response',
                   return_value=authenticated()):
            client.post('/auth/passkeys/login_verification',
                        json={'username': 'alice', 'redirect': '/', 'response': {}})

    db.session.expire_all()
    assert Passkey.query.filter_by(user_id=alice.id).first().used.year > 2020


def test_the_options_endpoint_answers_an_unknown_user_like_a_known_one(app, db_session):
    """Otherwise anyone could test whether an account exists. The unknown name gets a decoy credential, and its login
    then fails with the usual message.
    """
    _seed()
    client = app.test_client()

    with patch('app.auth.passkeys.cache.set') as cache_set:
        unknown = client.post('/auth/passkeys/login_options', json={'username': 'nobody'})
        known = client.post('/auth/passkeys/login_options', json={'username': 'alice'})

    assert unknown.status_code == known.status_code == 200
    assert unknown.content_type == known.content_type
    assert set(unknown.get_json()) == set(known.get_json())
    # Only alice's request has an account to store a challenge for.
    assert len(calls_for(cache_set, 'challenge_')) == 1


def test_the_verification_endpoint_does_not_name_an_unknown_user(app, db_session):
    _seed()
    client = app.test_client()

    with patch('app.auth.passkeys.parse_authentication_credential_json',
               return_value='CRED'):
        response = client.post('/auth/passkeys/login_verification',
                               json={'username': 'nobody', 'redirect': '/',
                                     'response': {}})

    assert response.get_json() == {'verified': False,
                                   'message': 'No valid passkeys found for nobody'}


def test_a_known_user_is_given_a_challenge(app, db_session):
    """The challenge is also cached under the user's id, where the verification endpoint reads it."""
    instance, alice = _seed()
    _passkey(alice)
    client = app.test_client()

    with patch('app.auth.passkeys.cache.set') as cache_set:
        response = client.post('/auth/passkeys/login_options',
                               json={'username': 'alice'})

    assert response.content_type == 'application/json'
    assert 'challenge' in response.get_json()
    # Asserted on the set: the tests use NullCache, so a get returns None even for a challenge that was saved.
    assert [c.args[0] for c in calls_for(cache_set, 'challenge_')] == [f'challenge_{alice.id}']


def test_a_user_can_be_found_by_email(app, db_session):
    """The login form accepts a user name or an email address."""
    instance, alice = _seed()
    _passkey(alice)
    client = app.test_client()

    response = client.post('/auth/passkeys/login_options',
                           json={'username': 'alice@example.com'})

    assert 'challenge' in response.get_json()


@pytest.mark.parametrize('column, value', [
    ('banned', True),
    ('ap_id', 'alice@remote.example'),
])
def test_a_banned_or_remote_account_gets_no_usable_challenge(app, db_session, column, value):
    """A remote account has no local credential, and a banned one must not be able to log in. Both are answered like
    an unknown name, and no challenge is stored for them.
    """
    instance, alice = _seed()
    _passkey(alice)
    setattr(alice, column, value)
    db.session.commit()
    client = app.test_client()

    with patch('app.auth.passkeys.cache.set') as cache_set:
        response = client.post('/auth/passkeys/login_options', json={'username': 'alice'})

    # the decoy an unknown name gets. Names match by exact case here, so 'ALICE' is no account
    assert len(response.get_json()['allowCredentials']) == 1
    assert response.get_json()['allowCredentials'] == _offered(app, 'ALICE')
    assert calls_for(cache_set, 'challenge_') == []


def _offered(app, username):
    client = app.test_client()
    return client.post('/auth/passkeys/login_options', json={'username': username}).get_json()['allowCredentials']


def test_an_unknown_name_is_offered_one_stable_decoy_credential(app, db_session):
    """A name that got no credential, or a new one on each request, would show that no account has that name. The
    decoy's id is an HMAC of the lowercased name, so it stays the same.
    """
    _seed()
    client = app.test_client()

    first = client.post('/auth/passkeys/login_options', json={'username': 'nobody'}).get_json()
    again = client.post('/auth/passkeys/login_options', json={'username': 'NoBody'}).get_json()
    other = client.post('/auth/passkeys/login_options', json={'username': 'somebody'}).get_json()

    assert len(first['allowCredentials']) == 1
    assert first['allowCredentials'] == again['allowCredentials']
    assert first['allowCredentials'] != other['allowCredentials']
    assert first['challenge'] != again['challenge']


def test_the_decoy_looks_like_a_real_credential(app, db_session):
    """The same keys and type as a real credential, and an id of a plausible length."""
    instance, alice = _seed()
    _passkey(alice, passkey_id=base64.b64encode(bytes(32)).decode())
    client = app.test_client()

    real = client.post('/auth/passkeys/login_options', json={'username': 'alice'}).get_json()['allowCredentials']
    decoy = client.post('/auth/passkeys/login_options', json={'username': 'nobody'}).get_json()['allowCredentials']

    assert len(real) == len(decoy) == 1
    assert set(real[0]) == set(decoy[0])
    assert real[0]['type'] == decoy[0]['type']
    assert len(real[0]['id']) == len(decoy[0]['id'])


def test_an_account_with_no_passkeys_is_offered_the_decoy(app, db_session):
    """Otherwise the answer would show that the account exists and has no passkey."""
    _seed()

    assert _offered(app, 'alice') == _offered(app, 'ALICE')
    assert len(_offered(app, 'alice')) == 1


def test_the_challenge_offers_every_stored_credential(app, db_session):
    """The browser uses the list to pick a credential the device holds. Two are stored, so returning only the first
    would fail.
    """
    from app.auth.passkeys import allowed_credentials

    instance, alice = _seed()
    _passkey(alice, device='phone', passkey_id=base64.b64encode(b'one').decode())
    _passkey(alice, device='laptop', passkey_id=base64.b64encode(b'two').decode())

    with app.test_request_context('/'):
        credentials = allowed_credentials(alice)

    assert sorted(c.id for c in credentials) == [b'one', b'two']


def test_an_account_with_no_credentials_offers_an_empty_list(app, db_session):
    from app.auth.passkeys import allowed_credentials

    instance, alice = _seed()

    with app.test_request_context('/'):
        assert allowed_credentials(alice) == []


def test_a_valid_passkey_logs_the_owner_in(app, db_session):
    instance, alice = _seed()
    _passkey(alice)
    client = app.test_client()

    with patch('app.auth.passkeys.parse_authentication_credential_json',
               return_value='CRED'):
        with patch('app.auth.passkeys.verify_authentication_response',
                   return_value=authenticated()):
            response = client.post('/auth/passkeys/login_verification',
                                   json={'username': 'alice', 'redirect': '/feed',
                                         'response': {}})

    assert response.get_json() == {'verified': True, 'redirectTo': '/feed'}
    with client.session_transaction() as sess:
        assert str(sess['_user_id']) == str(alice.id)


def test_the_login_is_verified_against_this_host_and_challenge(app, db_session):
    """These three arguments bind an assertion to this site and this login attempt. The library is patched, so the
    login succeeds even with a wrong one, and only the arguments show the mistake.
    """
    instance, alice = _seed()
    _passkey(alice)
    client = app.test_client()

    with patch('app.auth.passkeys.cache.get', side_effect=get_for('challenge_', 'CHALLENGE')):
        with patch('app.auth.passkeys.parse_authentication_credential_json',
                   return_value='CRED'):
            with patch('app.auth.passkeys.verify_authentication_response',
                   return_value=authenticated()) as verify:
                client.post('/auth/passkeys/login_verification',
                            json={'username': 'alice', 'redirect': '/',
                                  'response': {}})

    assert verify.call_args.kwargs['expected_rp_id'] == 'test.piefed.local'
    assert verify.call_args.kwargs['expected_origin'] == 'https://test.piefed.local'
    assert verify.call_args.kwargs['expected_challenge'] == 'CHALLENGE'
    assert verify.call_args.kwargs['credential'] == 'CRED'


def test_a_passkey_login_is_remembered(app, db_session):
    """A passkey belongs to a device, so the session should outlast the browser being closed."""
    instance, alice = _seed()
    _passkey(alice)
    client = app.test_client()

    with patch('app.auth.passkeys.parse_authentication_credential_json',
               return_value='CRED'):
        with patch('app.auth.passkeys.verify_authentication_response',
                   return_value=authenticated()):
            response = client.post('/auth/passkeys/login_verification',
                                   json={'username': 'alice', 'redirect': '/',
                                         'response': {}})

    cookies = response.headers.getlist('Set-Cookie')
    assert any('remember_token=' in cookie for cookie in cookies)


def test_a_login_with_no_redirect_goes_to_the_front_page(app, db_session):
    """The browser sends an empty string when it has no page to return to."""
    instance, alice = _seed()
    _passkey(alice)
    client = app.test_client()

    with patch('app.auth.passkeys.parse_authentication_credential_json',
               return_value='CRED'):
        with patch('app.auth.passkeys.verify_authentication_response',
                   return_value=authenticated()):
            response = client.post('/auth/passkeys/login_verification',
                                   json={'username': 'alice', 'redirect': '',
                                         'response': {}})

    assert response.get_json()['redirectTo'] == '/'


def test_the_second_passkey_is_tried_when_the_first_fails(app, db_session):
    """Someone whose device holds the second credential must still get in. A test with one passkey would not notice if
    the first failure ended the login.
    """
    instance, alice = _seed()
    _passkey(alice, device='phone', passkey_id=base64.b64encode(b'one').decode())
    _passkey(alice, device='laptop', passkey_id=base64.b64encode(b'two').decode())
    client = app.test_client()

    attempts = [InvalidAuthenticationResponse('first one is not this device'), authenticated()]

    with patch('app.auth.passkeys.parse_authentication_credential_json',
               return_value='CRED'):
        with patch('app.auth.passkeys.verify_authentication_response',
                   side_effect=attempts):
            response = client.post('/auth/passkeys/login_verification',
                                   json={'username': 'alice', 'redirect': '/',
                                         'response': {}})

    assert response.get_json()['verified'] is True


def test_a_public_key_cannot_be_stored_as_text_at_all():
    """The login uses the stored key as it is, with no handling for text. That is only safe while the column is
    binary.
    """
    from app.models import Passkey as PasskeyModel
    from sqlalchemy import LargeBinary

    assert isinstance(PasskeyModel.__table__.c.public_key.type, LargeBinary)


def test_a_public_key_stored_as_bytes_is_used_as_it_is(app, db_session):
    instance, alice = _seed()
    client = app.test_client()
    _passkey(alice)

    with patch('app.auth.passkeys.parse_authentication_credential_json',
               return_value='CRED'):
        with patch('app.auth.passkeys.verify_authentication_response',
                   return_value=authenticated()) as verify:
            client.post('/auth/passkeys/login_verification',
                        json={'username': 'alice', 'redirect': '/', 'response': {}})

    assert verify.call_args.kwargs['credential_public_key'] == b'rawkey'


def test_the_passkey_list_needs_a_login(app, db_session):
    _seed()
    client = app.test_client()

    response = client.get('/user/passkeys')

    assert response.status_code == 302
    assert '/auth/login' in response.headers['Location']


def test_the_passkey_list_shows_the_owners_credentials(app, db_session):
    instance, alice = _seed()
    _passkey(alice, device='phone')
    client = app.test_client()
    login(client, alice)

    with patch('app.user.passkeys.render_template', return_value='rendered') as render:
        response = client.get('/user/passkeys')

    assert response.status_code == 200
    assert [p.device for p in render.call_args.kwargs['passkeys']] == ['phone']
    assert render.call_args.kwargs['add_passkey'] is False


def test_the_list_opens_the_add_dialog_when_asked(app, db_session):
    """The flag counts when it is present, even with no value."""
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.user.passkeys.render_template', return_value='rendered') as render:
        client.get('/user/passkeys?add=')

    assert render.call_args.kwargs['add_passkey'] is True


def test_a_passkey_can_be_deleted_by_its_owner(app, db_session):
    instance, alice = _seed()
    passkey = _passkey(alice)
    client = app.test_client()
    login(client, alice)

    token = csrf(app, client)

    response = client.post(f'/user/passkeys/delete/{passkey.id}',
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert Passkey.query.filter_by(id=passkey.id).first() is None


def test_a_passkey_cannot_be_deleted_by_anyone_else(app, db_session):
    """Without the owner check, anyone could delete any passkey by its id."""
    instance, alice = _seed()
    bob = make_user(instance, 'bob', local=True)
    db.session.commit()
    victim = _passkey(alice)
    client = app.test_client()
    login(client, bob)

    token = csrf(app, client)

    response = client.post(f'/user/passkeys/delete/{victim.id}',
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert Passkey.query.filter_by(id=victim.id).first() is not None


def test_deleting_a_passkey_that_is_not_there_is_not_an_error(app, db_session):
    """A delete that was submitted twice redirects instead of failing."""
    instance, alice = _seed()
    kept = _passkey(alice)
    client = app.test_client()
    login(client, alice)

    token = csrf(app, client)

    response = client.post('/user/passkeys/delete/9999',
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert response.headers['Location'].endswith('/user/passkeys')
    assert Passkey.query.filter_by(user_id=alice.id).all() == [kept]


def test_the_registration_options_carry_the_site_and_the_user(app, db_session):
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.user.passkeys.cache.set') as cache_set:
        response = client.post('/user/passkeys/registration/options')

    assert response.content_type == 'application/json'
    body = response.get_json()
    # rp.id binds the credential to this host: no other site is offered it, and this site accepts no other's.
    assert body['rp']['id'] == 'test.piefed.local'
    assert body['rp']['name'] == 'Test Site'
    assert body['user']['name'] == alice.user_name
    assert [c.args[0] for c in calls_for(cache_set, 'challenge_')] == [f'challenge_{alice.id}']


def test_the_registration_options_exclude_credentials_already_registered(app, db_session):
    """The browser uses this list to stop a device from registering twice."""
    from app.user.passkeys import exclude_credentials

    instance, alice = _seed()
    _passkey(alice, passkey_id=base64.b64encode(b'one').decode())
    client = app.test_client()
    login(client, alice)

    with client:
        client.get('/user/passkeys')
        credentials = exclude_credentials()

    assert [c.id for c in credentials] == [b'one']


def test_a_user_with_no_credentials_excludes_nothing(app, db_session):
    from app.user.passkeys import exclude_credentials

    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    with client:
        client.get('/user/passkeys')

        assert exclude_credentials() == []


@pytest.mark.parametrize('user_id, expected', [
    (1, b'\x01'),
    (255, b'\xff'),
    (256, b'\x01\x00'),
])
def test_a_user_handle_is_the_id_as_bytes(user_id, expected):
    """256 needs a second byte, so a handle of a fixed one-byte width would fail."""
    from app.user.passkeys import bytes_to_integer, integer_to_bytes

    assert integer_to_bytes(user_id) == expected
    assert bytes_to_integer(expected) == user_id


def test_registering_a_passkey_stores_it_against_the_owner(app, db_session):
    """The credential id is stored as base64 and the public key raw, which is how app/auth/passkeys.py reads them."""
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)
    verification = type('Verification', (), {'credential_id': b'newcred',
                                             'credential_public_key': b'newkey',
                                             'sign_count': 0})()

    with patch('app.user.passkeys.parse_registration_credential_json',
               return_value='CRED'):
        with patch('app.user.passkeys.verify_registration_response',
                   return_value=verification):
            response = client.post('/user/passkeys/registration/verification',
                                   json={'response': {}, 'device': 'laptop'})

    assert response.data == alice.user_name.encode()
    stored = Passkey.query.filter_by(user_id=alice.id).first()
    assert stored.device == 'laptop'
    assert stored.passkey_id == base64.b64encode(b'newcred').decode()
    assert stored.public_key == b'newkey'


def test_a_registration_the_library_rejects_stores_nothing(app, db_session):
    """Checks the table as well as the answer: a handler could store the passkey and still answer 'FAILED'."""
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.user.passkeys.parse_registration_credential_json',
               return_value='CRED'):
        with patch('app.user.passkeys.verify_registration_response',
                   side_effect=InvalidRegistrationResponse('nope')):
            response = client.post('/user/passkeys/registration/verification',
                                   json={'response': {}, 'device': 'laptop'})

    assert response.data == b'FAILED'
    assert Passkey.query.filter_by(user_id=alice.id).first() is None


def test_the_registration_is_verified_against_this_host(app, db_session):
    """A credential made for another site must not verify here."""
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)
    verification = type('Verification', (), {'credential_id': b'c',
                                             'credential_public_key': b'k',
                                             'sign_count': 0})()

    with patch('app.user.passkeys.parse_registration_credential_json',
               return_value='CRED'):
        with patch('app.user.passkeys.verify_registration_response',
                   return_value=verification) as verify:
            client.post('/user/passkeys/registration/verification',
                        json={'response': {}, 'device': 'laptop'})

    assert verify.call_args.kwargs['expected_rp_id'] == 'test.piefed.local'
    assert verify.call_args.kwargs['expected_origin'] == 'https://test.piefed.local'


def test_the_registration_stores_the_authenticators_sign_count(app, db_session):
    """The authenticator may already have been used elsewhere, so its count need not start at 0."""
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)
    verification = type('Verification', (), {'credential_id': b'c',
                                             'credential_public_key': b'k',
                                             'sign_count': 97})()

    with patch('app.user.passkeys.parse_registration_credential_json',
               return_value='CRED'):
        with patch('app.user.passkeys.verify_registration_response',
                   return_value=verification):
            client.post('/user/passkeys/registration/verification',
                        json={'response': {}, 'device': 'laptop'})

    assert Passkey.query.filter_by(user_id=alice.id).first().counter == 97
