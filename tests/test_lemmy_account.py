"""A person's account in Lemmy's API: signing up and out, the password, the email check, deleting the account, its
settings file and its uploads. They keep the web's rules and answer in Lemmy 0.19.11's models. Two-factor login cannot
be set up or changed here.
"""
import json
from unittest.mock import patch

import pyotp
import pytest

import app as app_pkg
from app import cache, db
from app.models import File, RevokedToken, User, UserRegistration, UserTotpSecret, user_file
from tests import lemmy_app_contract as contract
from app.utils import set_setting
from tests.factories import admin_role, grant_role, make_admin, make_user

PASSWORD = 'correct horse battery'


def _bearer(user) -> dict:
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """A signed-in local person with a password."""
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    cache.clear()
    person = make_user(None, 'lemmyaccount', local=True)
    person.set_password(PASSWORD)
    db.session.commit()
    return {'person': person, 'client': app.test_client(), 'headers': _bearer(person)}


def _call(world, method, path, json_body=None, model=None, headers=None, **kwargs):
    """Make a request that must work, check the answer against Lemmy's `model`, and return its JSON."""
    response = getattr(world['client'], method)(path, json=json_body, headers=world['headers'] if headers is None
                                                else headers, **kwargs)
    assert response.status_code == 200, response.get_data(as_text=True)
    if model:
        assert (found := contract.problems(response.get_json(), model)) == [], found
    return response.get_json()


def _refused(world, method, path, json_body=None, headers=None, status=400):
    """Make a request that must be refused with `status`, and return the error it names."""
    response = getattr(world['client'], method)(path, json=json_body, headers=world['headers'] if headers is None
                                                else headers)
    assert response.status_code == status, response.get_data(as_text=True)
    return response.get_json()['error']


def test_logging_out_revokes_the_token(world):
    assert _call(world, 'post', '/api/v3/user/logout') == {'success': True}
    assert RevokedToken.query.count() == 1
    assert _refused(world, 'get', '/api/v3/user/validate_auth', status=401) == 'incorrect_login'


def test_a_person_signs_up_with_lemmys_fields(world, api_baseline):
    site = api_baseline.site
    site.registration_mode, site.application_question, site.private_instance, site.tos_url = 'Open', '', False, None
    db.session.commit()
    set_setting('captcha_enabled', False)
    set_setting('email_verification', False)
    with patch('app.auth.util.finalize_user_setup'), patch('app.auth.util.sync_user_with_ldap'), \
            patch('app.auth.util.handle_abandoned_open_instance'):
        body = _call(world, 'post', '/api/v3/user/register', {
            'username': 'lemmysignup', 'password': PASSWORD, 'password_verify': PASSWORD,
            'email': 'signup@example.com', 'show_nsfw': None, 'captcha_uuid': None, 'honeypot': None,
            'answer': None}, 'LoginResponse', headers={})
    user = User.query.filter_by(user_name='lemmysignup').one()
    assert body['jwt'] and body['registration_created'] is False and user.email == 'signup@example.com'


def test_a_sign_up_with_passwords_that_differ_is_refused(world):
    error = _refused(world, 'post', '/api/v3/user/register', {'username': 'lemmymismatch', 'password': PASSWORD,
                                                             'password_verify': 'something else'}, {})
    assert error and User.query.filter_by(user_name='lemmymismatch').count() == 0
    assert _refused(world, 'post', '/api/v3/user/register', {'username': 'lemmynopassword'}, {})


def test_a_captcha_is_lemmys_or_none(world, monkeypatch):
    monkeypatch.setattr('app.api.alpha.utils.user.captcha_enabled', lambda: False)
    assert _call(world, 'get', '/api/v3/user/get_captcha', headers={}, model='GetCaptchaResponse') == {'ok': None}
    monkeypatch.setattr('app.api.alpha.utils.user.captcha_enabled', lambda: True)
    body = _call(world, 'get', '/api/v3/user/get_captcha', headers={}, model='GetCaptchaResponse')
    assert body['ok']['uuid'] and body['ok']['png'] and body['ok']['wav']


def test_the_password_is_changed_after_the_current_one(world):
    body = _call(world, 'put', '/api/v3/user/change_password', {'new_password': 'a new password here',
                                                                'new_password_verify': 'a new password here',
                                                                'old_password': PASSWORD}, 'LoginResponse')
    assert world['person'].check_password('a new password here')
    assert _call(world, 'get', '/api/v3/user/validate_auth', headers={'Authorization': f"Bearer {body['jwt']}"}) == \
        {'success': True}


@pytest.mark.parametrize('body,error', [
    ({'new_password': 'a new password', 'new_password_verify': 'a new password', 'old_password': 'wrong'},
     'incorrect_login'),
    ({'new_password': 'a new password', 'new_password_verify': 'another one', 'old_password': PASSWORD},
     'passwords_do_not_match'),
    ({'new_password': 'short', 'new_password_verify': 'short', 'old_password': PASSWORD}, 'invalid_password'),
    ({'new_password': 'x' * 130, 'new_password_verify': 'x' * 130, 'old_password': PASSWORD}, 'invalid_password'),
    ({'new_password': 'a new password', 'old_password': PASSWORD}, 'invalid_request')])
def test_a_password_change_the_web_would_refuse_is_refused(world, body, error):
    assert _refused(world, 'put', '/api/v3/user/change_password', body) == error
    assert world['person'].check_password(PASSWORD)


def test_a_directory_that_fails_does_not_undo_a_password_change(world):
    with patch('app.shared.account.sync_user_to_ldap', side_effect=RuntimeError('down')), \
            patch('app.shared.account.log_ldap_sync_failure') as logged:
        _call(world, 'put', '/api/v3/user/change_password', {'new_password': 'a new password here',
                                                             'new_password_verify': 'a new password here',
                                                             'old_password': PASSWORD}, 'LoginResponse')
    assert world['person'].check_password('a new password here') and logged.called


def test_a_reset_link_is_sent_and_the_answer_never_says_whether(world):
    with patch('app.auth.util.send_password_reset_email') as sent:
        for email in ('lemmyaccount@example.com', 'nobody@example.com', 'postmaster@example.com'):
            assert _call(world, 'post', '/api/v3/user/password_reset', {'email': email}, headers={}) == \
                {'success': True}
    assert [call.args[0].id for call in sent.call_args_list] == [world['person'].id]
    assert _refused(world, 'post', '/api/v3/user/password_reset', {}, {}) == 'invalid_request'


def test_a_reset_token_sets_the_password_once(world):
    token = world['person'].get_reset_password_token()
    assert _call(world, 'post', '/api/v3/user/password_change', {'token': token, 'password': 'reset password here',
                                                                 'password_verify': 'reset password here'},
                 headers={}) == {'success': True}
    assert world['person'].check_password('reset password here')
    assert _refused(world, 'post', '/api/v3/user/password_change', {'token': token, 'password': 'again and again',
                                                                    'password_verify': 'again and again'},
                    {}) == 'token_not_found'  # the token dies with the password it was issued for
    fresh = world['person'].get_reset_password_token()
    assert _refused(world, 'post', '/api/v3/user/password_change', {'token': fresh, 'password': 'one password',
                                                                    'password_verify': 'two passwords'},
                    {}) == 'passwords_do_not_match'


def test_the_emailed_check_verifies_the_address(world):
    person = world['person']
    person.verified, person.verification_token = False, 'lemmytoken123'
    db.session.add(UserRegistration(user_id=person.id, answer='hi', status=-1))
    db.session.commit()
    with patch('app.auth.util.notify_admins_of_registration') as notified:
        assert _call(world, 'post', '/api/v3/user/verify_email', {'token': 'lemmytoken123'}, headers={}) == \
            {'success': True}
    assert person.verified is True and person.verification_token != 'lemmytoken123' and notified.called
    assert UserRegistration.query.filter_by(user_id=person.id).one().status == 0
    assert _refused(world, 'post', '/api/v3/user/verify_email', {'token': 'lemmytoken123'}, {}) == 'token_not_found'
    token = person.verification_token
    assert _call(world, 'post', '/api/v3/user/verify_email', {'token': token}, headers={}) == {'success': True}
    person.banned = True
    db.session.commit()
    assert _refused(world, 'post', '/api/v3/user/verify_email', {'token': token}, {}) == 'site_ban'


def test_an_account_is_deleted_after_its_password(world):
    assert _refused(world, 'post', '/api/v3/user/delete_account', {'password': 'wrong', 'delete_content': True}) == \
        'incorrect_login'
    assert world['person'].banned is False
    with patch('app.user.routes.send_deletion_requests') as sent:
        assert _call(world, 'post', '/api/v3/user/delete_account', {'password': PASSWORD, 'delete_content': False}) == \
            {'success': True}
    person = db.session.get(User, world['person'].id)
    assert person.banned is True and person.email == f'deleted_{person.id}@deleted.com' and sent.delay.called


def test_the_first_account_is_never_deleted(world, api_baseline):
    first = api_baseline.user1
    first.set_password(PASSWORD)
    db.session.commit()
    assert _refused(world, 'post', '/api/v3/user/delete_account', {'password': PASSWORD}, _bearer(first)) == \
        'couldnt_update_user'
    assert first.banned is False


def test_the_settings_file_is_exported_and_imported(world):
    exported = _call(world, 'get', '/api/v3/user/export_settings')
    assert exported['display_name'] == world['person'].title and 'followed_communities' in exported
    with patch('app.user.routes.import_settings_task') as task:
        assert _call(world, 'post', '/api/v3/user/import_settings', exported) == {'success': True}
    user_id, key = task.delay.call_args.args
    assert user_id == world['person'].id and json.loads(app_pkg.redis_client.get(key)) == exported
    assert _refused(world, 'post', '/api/v3/user/import_settings', {}) == 'invalid_request'


def test_a_settings_file_larger_than_the_web_takes_is_refused(world, monkeypatch):
    monkeypatch.setattr('app.lemmy.account.SETTINGS_IMPORT_MAX_BYTES', 10)
    with patch('app.user.routes.import_settings_task') as task:
        assert _refused(world, 'post', '/api/v3/user/import_settings', {'display_name': 'a long name'}) == \
            'invalid_request'
    assert not task.delay.called


def test_an_admin_cannot_give_up_their_own_admin_role(world):
    admin = make_admin(make_user(None, 'lemmyleaving', local=True))
    assert _refused(world, 'post', '/api/v3/user/leave_admin', headers=_bearer(admin)) == 'cannot_leave_admin'
    assert admin.is_admin()
    assert _refused(world, 'post', '/api/v3/user/leave_admin') == 'not_an_admin'


def test_the_first_account_may_give_up_its_admin_role(world, api_baseline):
    grant_role(api_baseline.user1, admin_role())
    body = _call(world, 'post', '/api/v3/user/leave_admin', headers=_bearer(api_baseline.user1),
                 model='GetSiteResponse')
    assert body['my_user']['local_user_view']['person']['id'] == 1


def test_the_logins_are_none_and_the_dialog_is_marked(world):
    assert _call(world, 'get', '/api/v3/user/list_logins') == []
    assert _call(world, 'post', '/api/v3/user/donation_dialog_shown') == {'success': True}
    for method, path in (('get', '/api/v3/user/list_logins'), ('post', '/api/v3/user/donation_dialog_shown'),
                         ('post', '/api/v3/user/totp/generate'), ('get', '/api/v3/account/list_media'),
                         ('get', '/api/v3/user/export_settings')):
        assert _refused(world, method, path, headers={}, status=401) == 'incorrect_login'


def test_two_factor_login_is_not_changed_by_a_token_alone(world):
    """Lemmy's generate and update carry no password, so a stolen token could use them. They are refused; two-factor
    login is set up on the web.
    """
    assert _refused(world, 'post', '/api/v3/user/totp/generate') == 'couldnt_generate_totp'
    for body in ({'totp_token': '123456', 'enabled': True}, {'totp_token': '123456', 'enabled': False}, {}):
        assert _refused(world, 'post', '/api/v3/user/totp/update', body) == 'couldnt_update_user'
    assert UserTotpSecret.query.filter_by(user_id=world['person'].id).count() == 0


def test_the_persons_uploads_are_listed_by_the_name_pictrs_serves(world):
    stored = File(file_name='cat.png', source_url='https://test.piefed.local/static/media/cat.png')
    db.session.add(stored)
    db.session.commit()
    db.session.execute(user_file.insert().values(user_id=world['person'].id, file_id=stored.id))
    db.session.commit()
    body = _call(world, 'get', '/api/v3/account/list_media', model='ListMediaResponse')
    assert [image['person']['id'] for image in body['images']] == [world['person'].id]
    alias = body['images'][0]['local_image']['pictrs_alias']
    served = world['client'].get(f'/pictrs/image/{alias}')
    assert served.status_code == 302 and served.headers['Location'].endswith('/static/media/cat.png')
