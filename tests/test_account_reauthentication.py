"""A person's password, their two-factor login and the account itself change from any app, its own or another's, only by
a request that re-authenticates: the current password and, on an account with two-factor login, a current code from its
secret, in the login's shared bucket of codes (app.shared.account.reauthenticate). A token alone is never enough. One
rule for PeerTube's, Pixelfed's and Lemmy's (v3 and v4) endpoints; each refuses in its own shape. The first account is
never deleted, and a new password ends every token."""
import time

import pyotp
import pytest
from werkzeug.exceptions import TooManyRequests

from app import db, limiter
from app.models import OAuthToken, User, UserTotpSecret
from app.oauth_server import tokens
import app.shared.account as shared_account
from tests.conftest import clear_stale_redis_keys
from tests.factories import make_user

PASSWORD = 'the current password'
NEW = 'a brand new password'
SCOPES = 'read write follow push security:read security:write'
AWAY = {'REMOTE_ADDR': '203.0.113.21'}   # 127.0.0.1 is trusted, so never limited


def _wrong(totp) -> str:
    """A code that is not right now, nor in the steps around it."""
    now = time.time()
    taken = {totp.at(now + 30 * step) for step in range(-2, 3)}
    return next(code for code in ('123456', '654321', '111111', '222222', '333333') if code not in taken)


def _person(name: str, two_factor: bool):
    person = make_user(None, name, local=True)
    person.set_password(PASSWORD)
    db.session.commit()
    if not two_factor:
        return person, None
    secret = pyotp.random_base32()
    stored = UserTotpSecret(user_id=person.id)
    stored.set_secret(secret)
    db.session.add(stored)
    db.session.commit()
    return person, pyotp.TOTP(secret)


def _app_token(person, scopes: str = SCOPES) -> dict:
    """Another app's token, which the endpoints treat like the instance's own client."""
    registered, _secret = tokens.register_app('Some app', ['https://app.example/cb'], scopes, None)
    access, _refresh = tokens.issue_token(registered, person, scopes)
    return {'Authorization': f'Bearer {access}'}


def _lemmy(person) -> dict:
    return {'Authorization': f'Bearer {person.encode_jwt_token()}'}


def _fresh(person) -> User:
    db.session.expire_all()
    return db.session.get(User, person.id)


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    return app.test_client()


# Each protocol's password change, called alike: (client, person, password, code, headers, environ).

def _peertube_change(client, person, password, code, headers=None, environ=None):
    body = {'password': NEW}
    if password is not None:
        body['currentPassword'] = password
    extra = {'x-peertube-otp': code} if code is not None else {}
    return client.put('/api/v1/users/me', json=body, headers={**(headers or _app_token(person)), **extra},
                      environ_base=environ or {})


def _pixelfed_change(client, person, password, code, headers=None, environ=None):
    body = {'new_password': NEW, 'confirm_password': NEW}
    if password is not None:
        body['current_password'] = password
    if code is not None:
        body['code'] = code
    return client.post('/api/v1.1/accounts/change-password', json=body, headers=headers or _app_token(person),
                       environ_base=environ or {})


def _lemmy_change(prefix):
    path = '/api/v3/user/change_password' if prefix == 'v3' else '/api/v4/account/auth/change_password'

    def change(client, person, password, code, headers=None, environ=None):
        body = {'new_password': NEW, 'new_password_verify': NEW}
        if password is not None:
            body['old_password'] = password
        if code is not None:
            body['totp_2fa_token'] = code
        return client.put(path, json=body, headers=headers or _lemmy(person), environ_base=environ or {})
    return change


def _refused_as(protocol: str, response, reason: str):
    """Each protocol's own refusal: PeerTube's problem 403, Pixelfed's Laravel 422, Lemmy's 400 with its code."""
    if protocol == 'peertube':
        assert response.status_code == 403 and response.mimetype == 'application/problem+json', response.data
    elif protocol == 'pixelfed':
        assert response.status_code == 422 and response.get_json()['errors'], response.data
    else:
        # v4 answers a wrong login 401, as Lemmy 1.0 does (app.lemmy.v4.errors).
        assert response.status_code in (400, 401) and response.get_json()['error'] == reason, response.data


CHANGES = [('peertube', _peertube_change), ('pixelfed', _pixelfed_change), ('lemmy', _lemmy_change('v3')),
           ('lemmy', _lemmy_change('v4'))]
IDS = ['peertube', 'pixelfed', 'lemmy-v3', 'lemmy-v4']


@pytest.mark.parametrize('protocol, change', CHANGES, ids=IDS)
def test_a_token_alone_changes_no_password(world, protocol, change):
    person, _totp = _person(f'reauthtok{IDS[CHANGES.index((protocol, change))].replace("-", "")}', False)
    response = change(world, person, None, None)
    if protocol == 'lemmy':
        assert response.status_code == 400 and response.get_json()['error'] == 'invalid_request'
    else:
        _refused_as(protocol, response, 'incorrect_login')
    assert _fresh(person).check_password(PASSWORD)


@pytest.mark.parametrize('protocol, change', CHANGES, ids=IDS)
def test_a_wrong_password_changes_nothing(world, protocol, change):
    person, _totp = _person(f'reauthwrong{IDS[CHANGES.index((protocol, change))].replace("-", "")}', False)
    _refused_as(protocol, change(world, person, 'not it', None), 'incorrect_login')
    assert _fresh(person).check_password(PASSWORD)


@pytest.mark.parametrize('protocol, change', CHANGES, ids=IDS)
def test_a_two_factor_account_needs_a_right_code(world, protocol, change):
    person, totp = _person(f'reauthcode{IDS[CHANGES.index((protocol, change))].replace("-", "")}', True)
    _refused_as(protocol, change(world, person, PASSWORD, None), 'missing_totp_token')
    _refused_as(protocol, change(world, person, PASSWORD, _wrong(totp)), 'incorrect_totp_token')
    assert _fresh(person).check_password(PASSWORD)
    _refused_as(protocol, change(world, person, 'not it', totp.now()), 'incorrect_login')
    response = change(world, person, PASSWORD, totp.now())
    assert response.status_code in (200, 204), response.data
    assert _fresh(person).check_password(NEW)


@pytest.mark.parametrize('protocol, change', CHANGES, ids=IDS)
def test_a_right_request_changes_the_password_and_ends_every_token(world, protocol, change):
    person, _totp = _person(f'reauthok{IDS[CHANGES.index((protocol, change))].replace("-", "")}', False)
    other = _app_token(person)
    response = change(world, person, PASSWORD, None)
    assert response.status_code in (200, 204), response.data
    assert _fresh(person).check_password(NEW)
    if protocol == 'pixelfed':
        assert response.get_json()['id'] == str(person.id)
    assert world.get('/api/v1/accounts/verify_credentials', headers=other).status_code == 401


# Each protocol's deletion of the account, called alike.

def _peertube_delete(client, person, password, code, headers=None):
    body = {} if password is None else {'currentPassword': password}
    extra = {'x-peertube-otp': code} if code is not None else {}
    return client.delete('/api/v1/users/me', json=body, headers={**(headers or _app_token(person)), **extra})


def _pixelfed_delete(client, person, password, code, headers=None):
    body = {} if password is None else {'current_password': password}
    if code is not None:
        body['code'] = code
    return client.post('/api/v2.1/account/remove/permanent', json=body, headers=headers or _app_token(person))


def _lemmy_delete(prefix):
    def delete(client, person, password, code, headers=None):
        body = {'delete_content': True}
        if password is not None:
            body['password'] = password
        if code is not None:
            body['totp_2fa_token'] = code
        if prefix == 'v3':
            return client.post('/api/v3/user/delete_account', json=body, headers=headers or _lemmy(person))
        return client.delete('/api/v4/account', json=body, headers=headers or _lemmy(person))
    return delete


DELETES = [('peertube', _peertube_delete), ('pixelfed', _pixelfed_delete), ('lemmy', _lemmy_delete('v3')),
           ('lemmy', _lemmy_delete('v4'))]
DELETE_IDS = ['peertube', 'pixelfed', 'lemmy-v3', 'lemmy-v4']


@pytest.mark.parametrize('protocol, delete', DELETES, ids=DELETE_IDS)
def test_an_account_is_deleted_only_by_a_request_that_reauthenticates(world, protocol, delete):
    name = DELETE_IDS[DELETES.index((protocol, delete))].replace('-', '')
    person, totp = _person(f'reauthdel{name}', True)
    if protocol == 'lemmy':
        assert delete(world, person, None, None).get_json()['error'] == 'invalid_request'
    else:
        _refused_as(protocol, delete(world, person, None, None), 'incorrect_login')
    _refused_as(protocol, delete(world, person, 'not it', totp.now()), 'incorrect_login')
    _refused_as(protocol, delete(world, person, PASSWORD, None), 'missing_totp_token')
    _refused_as(protocol, delete(world, person, PASSWORD, _wrong(totp)), 'incorrect_totp_token')
    assert _fresh(person).banned is False
    response = delete(world, person, PASSWORD, totp.now())
    assert response.status_code == (204 if protocol == 'peertube' else 200), response.data
    assert _fresh(person).deleted or _fresh(person).banned
    if protocol == 'pixelfed':
        assert response.get_json() == {'message': 'Account deleted'}


def test_peertubes_deletion_takes_otp_token_in_the_body_and_needs_write(world):
    person, totp = _person('reauthdelpt', True)
    assert _peertube_delete(world, person, PASSWORD, None, headers=_app_token(person, 'read')).status_code == 403
    assert _fresh(person).banned is False
    response = world.delete('/api/v1/users/me', json={'currentPassword': PASSWORD, 'otpToken': totp.now()},
                            headers=_app_token(person))
    assert response.status_code == 204 and _fresh(person).banned is True


def test_the_first_account_is_never_deleted_from_peertube(world, api_baseline):
    first = api_baseline.user1
    first.set_password(PASSWORD)
    db.session.commit()
    response = _peertube_delete(world, first, PASSWORD, None)
    assert response.status_code == 403 and response.mimetype == 'application/problem+json'
    assert 'first account' in response.get_json()['detail']
    assert _fresh(first).banned is False


def test_pixelfeds_deletion_asks_write_as_well_as_security_write(world):
    person, _totp = _person('reauthdelscope', False)
    response = _pixelfed_delete(world, person, PASSWORD, None, headers=_app_token(person, 'read security:write'))
    assert response.status_code == 403
    assert response.get_json() == {'error': 'This action is outside the authorized scopes'}
    assert response.headers['WWW-Authenticate'] == 'Bearer error="insufficient_scope", scope="write"'   # RFC 6750 §3.1
    assert _fresh(person).banned is False


def test_the_first_account_is_never_deleted_from_pixelfed(world, api_baseline):
    first = api_baseline.user1
    first.set_password(PASSWORD)
    db.session.commit()
    response = _pixelfed_delete(world, first, PASSWORD, None)
    assert response.status_code == 422 and response.get_json()['errors']
    assert _fresh(first).banned is False


@pytest.mark.parametrize('body', [{'current_password': PASSWORD, 'new_password': NEW},
                                  {'current_password': PASSWORD, 'new_password': NEW, 'confirm_password': 'other'},
                                  {'current_password': PASSWORD, 'new_password': 'short', 'confirm_password': 'short'}])
def test_pixelfeds_change_is_refused_as_laravel_refuses_a_form(world, body):
    person, _totp = _person('reauthpfform', False)
    response = world.post('/api/pixelfed/v1/accounts/change-password', data=body, headers=_app_token(person))
    assert response.status_code == 422 and response.get_json()['errors']
    assert _fresh(person).check_password(PASSWORD)


def test_peertube_two_factor_from_another_app_reauthenticates(world):
    """Another app's token sets up and turns off two-factor login: the password to begin, and the password and a code
    (in the header PeerTube's login sends it in) to end."""
    person, _totp = _person('reauthpt2fa', False)
    headers = _app_token(person)
    base = f'/api/v1/users/{person.id}/two-factor'
    assert world.post(f'{base}/request', json={}, headers=headers).status_code == 403
    assert world.post(f'{base}/request', json={'currentPassword': 'not it'}, headers=headers).status_code == 403
    otp = world.post(f'{base}/request', json={'currentPassword': PASSWORD}, headers=headers).get_json()['otpRequest']
    totp = pyotp.TOTP(otp['secret'])
    assert world.post(f'{base}/confirm-request', json={'requestToken': otp['requestToken'], 'otpToken': totp.now()},
                      headers=headers).status_code == 204
    assert world.post(f'{base}/disable', json={'currentPassword': PASSWORD}, headers=headers).status_code == 403
    assert world.post(f'{base}/disable', json={'currentPassword': PASSWORD}, headers={**headers, 'x-peertube-otp':
                      _wrong(totp)}).status_code == 403
    assert UserTotpSecret.query.filter_by(user_id=person.id).count() == 1
    assert world.post(f'{base}/disable', json={'currentPassword': PASSWORD}, headers={**headers, 'x-peertube-otp':
                      totp.now()}).status_code == 204
    assert UserTotpSecret.query.filter_by(user_id=person.id).count() == 0
    response = world.post(f'{base}/disable', json={'currentPassword': PASSWORD}, headers=headers)
    assert response.status_code == 400


def test_peertubes_confirmation_keeps_the_limiters_429(world, monkeypatch):
    person, _totp = _person('reauthpt429', False)
    headers = _app_token(person)
    otp = world.post(f'/api/v1/users/{person.id}/two-factor/request', json={'currentPassword': PASSWORD},
                     headers=headers).get_json()['otpRequest']
    monkeypatch.setattr('app.shared.account.totp_enable', lambda *args: (_ for _ in ()).throw(TooManyRequests()))
    response = world.post(f'/api/v1/users/{person.id}/two-factor/confirm-request',
                          json={'requestToken': otp['requestToken'], 'otpToken': '123456'}, headers=headers)
    assert response.status_code == 429


def test_a_secret_left_waiting_by_an_earlier_test_is_gone(app, world):
    """Ids are reused from test to test but Redis is not reset, so one test's waiting secret would be found by the next
    test's account of the same id. tests/conftest.py's db_session clears it before each test."""
    person, _totp = _person('reauthleaves', False)
    with app.test_request_context():
        shared_account.totp_begin(person, PASSWORD)
        assert shared_account.totp_pending(person) is not None
        clear_stale_redis_keys()
        assert shared_account.totp_pending(person) is None


def test_turning_two_factor_on_needs_a_secret_waiting(app, world):
    person, _totp = _person('reauthnopending', False)
    with app.test_request_context():
        with pytest.raises(Exception, match='missing_totp_secret'):
            shared_account.totp_enable(person, '123456')


@pytest.mark.parametrize('path', ['/api/v3/user/totp/generate', '/api/v4/account/auth/totp/generate'])
def test_lemmys_two_factor_setup_carries_no_password_and_is_refused(world, path):
    person, _totp = _person(f'reauthlg{path[6]}', False)
    response = world.post(path, json={}, headers=_lemmy(person))
    assert response.status_code == 400 and response.get_json()['error'] == 'couldnt_generate_totp'


@pytest.mark.parametrize('path', ['/api/v3/user/totp/update', '/api/v4/account/auth/totp/edit'])
def test_lemmys_two_factor_cannot_be_turned_off_by_a_code_alone(world, path):
    person, totp = _person(f'reauthlu{path[6]}', True)
    response = world.post(path, json={'totp_token': totp.now(), 'enabled': False}, headers=_lemmy(person))
    assert response.status_code == 400 and response.get_json()['error'] in ('couldnt_update_user', 'couldnt_update')
    assert UserTotpSecret.query.filter_by(user_id=person.id).count() == 1


@pytest.fixture
def limited(onion_guard_limits_limited_app, api_baseline, monkeypatch):
    """An app whose rate limits are on, with empty counters. Call it from AWAY: a trusted address is never limited."""
    monkeypatch.setitem(onion_guard_limits_limited_app.config, 'ENABLE_ALPHA_API', 'true')
    with onion_guard_limits_limited_app.app_context():
        limiter.reset()
        limiter.enabled = True
        try:
            yield onion_guard_limits_limited_app
        finally:
            limiter.reset()
            limiter.enabled = False


def test_password_guesses_share_one_bucket_across_the_apis(limited):
    """20 an hour per address, whichever API the guess came by: the right password then gets the limiter's 429."""
    person, _totp = _person('reauthlimit', False)
    client = limited.test_client()
    headers = _app_token(person)
    statuses = [_peertube_change(client, person, 'not it', None, headers, AWAY).status_code for _ in range(10)]
    statuses += [_pixelfed_change(client, person, 'not it', None, headers, AWAY).status_code for _ in range(10)]
    assert statuses == [403] * 10 + [422] * 10
    assert _pixelfed_change(client, person, PASSWORD, None, headers, AWAY).status_code == 429
    assert _fresh(person).check_password(PASSWORD)


def test_codes_share_the_logins_bucket(limited):
    """A code tried here counts in the login's bucket of codes (10 in 5 minutes per address)."""
    person, totp = _person('reauthcodelimit', True)
    client = limited.test_client()
    headers = _app_token(person)
    statuses = [_peertube_change(client, person, PASSWORD, _wrong(totp), headers, AWAY).status_code
                for _ in range(10)]
    assert statuses == [403] * 10
    assert _peertube_change(client, person, PASSWORD, totp.now(), headers, AWAY).status_code == 429
    assert _fresh(person).check_password(PASSWORD)
    assert OAuthToken.query.filter_by(user_id=person.id, revoked_at=None).count() >= 1
