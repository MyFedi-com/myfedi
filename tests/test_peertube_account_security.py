"""The person's own password and two-factor login from PeerTube's app, through app.shared.account. Any app may ask, but
only for the token's own account. Changing the password, asking for a two-factor secret and turning two-factor off need
the current password in the request (403 without it). Turning two-factor on is confirmed by a code from the new secret,
and turning it off needs one from the current secret.
"""
import pyotp
import pytest

from app import db
from app.models import User, UserTotpSecret
from app.oauth_server import tokens
from tests.peertube_world import build, call

PASSWORD = 'the-current-password'


@pytest.fixture
def world(app, api_baseline):
    world = build(app, 'ptsec')
    world['person'].set_password(PASSWORD, revoke_sessions=False)
    db.session.commit()
    return world


def _me(world):
    return db.session.get(User, world['person'].id)


def test_the_password_is_changed_after_the_current_one(world):
    response = call(world, 'put', '/api/v1/users/me', json={'currentPassword': PASSWORD, 'password': 'a-new-password'})
    assert response.status_code == 204, response.get_data(as_text=True)
    db.session.expire_all()
    assert _me(world).check_password('a-new-password')


@pytest.mark.parametrize('body, status', [({'password': 'a-new-password'}, 403),
                                          ({'currentPassword': 'wrong', 'password': 'a-new-password'}, 403),
                                          ({'currentPassword': PASSWORD, 'password': 'short'}, 400)])
def test_a_password_change_is_refused_without_the_current_password_or_a_long_enough_one(world, body, status):
    response = call(world, 'put', '/api/v1/users/me', json=body)
    assert response.status_code == status and response.mimetype == 'application/problem+json'
    db.session.expire_all()
    assert _me(world).check_password(PASSWORD)


def test_other_fields_still_change_without_a_password(world):
    assert call(world, 'put', '/api/v1/users/me', json={'displayName': 'New name'}).status_code == 204
    assert _me(world).title == 'New name'


def _request(world, password=PASSWORD, user_id=None):
    return call(world, 'post', f"/api/v1/users/{user_id or world['person'].id}/two-factor/request",
                json={'currentPassword': password})


def test_two_factor_is_set_up_with_the_password_and_a_code(world):
    otp = _request(world).get_json()['otpRequest']
    assert otp['secret'] and otp['uri'].startswith('otpauth://') and otp['requestToken']
    assert UserTotpSecret.query.filter_by(user_id=world['person'].id).count() == 0
    wrong = call(world, 'post', f"/api/v1/users/{world['person'].id}/two-factor/confirm-request",
                 json={'requestToken': otp['requestToken'], 'otpToken': '000000' if pyotp.TOTP(otp['secret']).now()
                       != '000000' else '111111'})
    assert wrong.status_code == 400
    mismatched = call(world, 'post', f"/api/v1/users/{world['person'].id}/two-factor/confirm-request",
                      json={'requestToken': 'not-it', 'otpToken': pyotp.TOTP(otp['secret']).now()})
    assert mismatched.status_code == 400
    confirmed = call(world, 'post', f"/api/v1/users/{world['person'].id}/two-factor/confirm-request",
                     json={'requestToken': otp['requestToken'], 'otpToken': pyotp.TOTP(otp['secret']).now()})
    assert confirmed.status_code == 204, confirmed.get_data(as_text=True)
    assert UserTotpSecret.query.filter_by(user_id=world['person'].id).count() == 1
    assert _request(world).status_code == 400   # already on
    assert call(world, 'get', '/api/v1/users/me').get_json()['twoFactorEnabled'] is True


def test_two_factor_needs_the_current_password(world):
    assert _request(world, 'wrong').status_code == 403
    assert call(world, 'post', f"/api/v1/users/{world['person'].id}/two-factor/confirm-request",
                json={'requestToken': 'x', 'otpToken': '123456'}).status_code == 400   # nothing pending


def _on(world):
    secret = pyotp.random_base32()
    stored = UserTotpSecret(user_id=world['person'].id)
    stored.set_secret(secret)
    db.session.add(stored)
    db.session.commit()
    return pyotp.TOTP(secret)


def test_two_factor_is_turned_off_with_the_password_and_a_code(world):
    """A stolen password alone must not take the second factor away."""
    totp = _on(world)
    path = f"/api/v1/users/{world['person'].id}/two-factor/disable"
    wrong_code = '000000' if totp.now() != '000000' else '111111'
    for body in ({'currentPassword': 'wrong', 'otpToken': totp.now()}, {'currentPassword': PASSWORD},
                 {'currentPassword': PASSWORD, 'otpToken': wrong_code}):
        assert call(world, 'post', path, json=body).status_code == 403
        assert UserTotpSecret.query.filter_by(user_id=world['person'].id).count() == 1
    assert call(world, 'post', path, json={'currentPassword': PASSWORD, 'otpToken': totp.now()}).status_code == 204
    assert UserTotpSecret.query.filter_by(user_id=world['person'].id).count() == 0


def _third_party(world):
    registered, _secret = tokens.register_app('Another app', ['https://app.example/cb'], 'read write', None)
    access, _refresh = tokens.issue_token(registered, world['person'], 'read write')
    return {'Authorization': f'Bearer {access}'}


def test_another_apps_token_changes_the_password_when_the_request_reauthenticates(world):
    """Given the current password, any app may. test_account_reauthentication.py has the rest."""
    response = call(world, 'put', '/api/v1/users/me', headers=_third_party(world),
                    json={'currentPassword': PASSWORD, 'password': 'a-new-password'})
    assert response.status_code == 204
    db.session.expire_all()
    assert _me(world).check_password('a-new-password')


def test_another_app_still_edits_the_profile(world):
    assert call(world, 'put', '/api/v1/users/me', headers=_third_party(world), json={'displayName': 'Renamed'}
                ).status_code == 204


@pytest.mark.parametrize('kind', ['request', 'confirm-request', 'disable'])
def test_nobody_sets_up_anothers_two_factor(world, kind):
    response = call(world, 'post', f"/api/v1/users/{world['author'].id}/two-factor/{kind}",
                    json={'currentPassword': PASSWORD})
    assert response.status_code == 403


def test_the_account_is_not_deleted_by_a_token_alone(world):
    """PeerTube's own form does not send the current password, so its delete is refused."""
    response = call(world, 'delete', '/api/v1/users/me')
    assert response.status_code == 403 and response.mimetype == 'application/problem+json'
    assert _me(world).banned is False


def test_a_form_is_read_as_well_as_json(world):
    response = call(world, 'post', f"/api/v1/users/{world['person'].id}/two-factor/request",
                    data={'currentPassword': PASSWORD})
    assert response.status_code == 200 and response.get_json()['otpRequest']['secret']
