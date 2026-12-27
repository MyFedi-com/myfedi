"""A person's account in Lemmy 1.0's API: login, sign-up, password, settings, blocks and uploads. Most endpoints reuse
the /api/v3 functions or the alpha API's handlers, with their checks and rate limits; they answer in lemmy-js-client
1.0's types.
"""
import json
from unittest.mock import patch

import pyotp
import pytest

import app as app_pkg
from app import db
from app.models import File, Instance, InstanceBlock, RevokedToken, User, UserRegistration, UserTotpSecret, user_file
from app.lemmy import pictrs
from app.utils import set_setting
from tests.factories import make_community, make_instance, make_user
from tests.lemmy_v4_client import PASSWORD, bearer, call, refused


def test_login_is_v3_s_with_lemmy_1_s_codes(lemmy_v4):
    body = call(lemmy_v4, 'post', '/account/auth/login', {'username_or_email': 'lemmyfour', 'password': PASSWORD,
                                                          'stay_logged_in': True}, 'LoginResponse', headers={})
    assert body['jwt'] and body['registration_created'] is False
    assert refused(lemmy_v4, 'post', '/account/auth/login', {'username_or_email': 'lemmyfour', 'password': 'no'},
                   headers={}, status=401) == 'incorrect_login'
    assert refused(lemmy_v4, 'post', '/account/auth/login', {'username_or_email': 'lemmyfour'}, headers={},
                   status=401) == 'incorrect_login'


def test_login_asks_a_two_factor_account_for_its_code(lemmy_v4):
    secret = pyotp.random_base32()
    totp_secret = UserTotpSecret(user_id=lemmy_v4['person'].id)
    totp_secret.set_secret(secret)
    db.session.add(totp_secret)
    db.session.commit()
    body = {'username_or_email': 'lemmyfour', 'password': PASSWORD}
    assert refused(lemmy_v4, 'post', '/account/auth/login', body, headers={}) == 'missing_totp_token'
    assert refused(lemmy_v4, 'post', '/account/auth/login', {**body, 'totp_2fa_token': '000000'}, headers={}) == \
        'incorrect_totp_token'
    call(lemmy_v4, 'post', '/account/auth/login', {**body, 'totp_2fa_token': pyotp.TOTP(secret).now()},
         'LoginResponse', headers={})


def test_login_gives_no_token_to_an_account_that_has_not_finished_joining(lemmy_v4):
    db.session.add(UserRegistration(user_id=lemmy_v4['person'].id, status=0))
    db.session.commit()
    assert refused(lemmy_v4, 'post', '/account/auth/login', {'username_or_email': 'lemmyfour',
                                                             'password': PASSWORD}, headers={}) == \
        'registration_application_is_pending'


def test_logging_out_revokes_the_token(lemmy_v4):
    call(lemmy_v4, 'post', '/account/auth/logout')
    assert RevokedToken.query.count() == 1
    assert refused(lemmy_v4, 'get', '/account/validate_auth', status=401) == 'incorrect_login'


def test_sign_up_answers_no_token_for_an_account_that_waits(lemmy_v4):
    site = lemmy_v4['baseline'].site
    site.registration_mode, site.application_question, site.private_instance, site.tos_url = \
        'RequireApplication', 'Why?', False, None
    db.session.commit()
    set_setting('captcha_enabled', False)
    set_setting('email_verification', False)
    with patch('app.auth.util.finalize_user_setup'), patch('app.auth.util.sync_user_with_ldap'), \
            patch('app.auth.util.handle_abandoned_open_instance'), patch('app.auth.util.notify_admins_of_registration'):
        body = call(lemmy_v4, 'post', '/account/auth/register', {
            'username': 'lemmyfoursignup', 'password': PASSWORD, 'password_verify': PASSWORD,
            'email': 'signupfour@example.com', 'answer': 'Because'}, 'LoginResponse', headers={})
    assert 'jwt' not in body and body['registration_created'] is True
    assert User.query.filter_by(user_name='lemmyfoursignup').one().waiting_for_approval()


def test_a_captcha_is_lemmys_or_none(lemmy_v4, monkeypatch):
    monkeypatch.setattr('app.api.alpha.utils.user.captcha_enabled', lambda: False)
    assert call(lemmy_v4, 'get', '/account/auth/get_captcha', headers={}, model='GetCaptchaResponse') == {}


def test_the_password_is_reset_and_changed(lemmy_v4):
    with patch('app.auth.util.send_password_reset_email') as sent:
        call(lemmy_v4, 'post', '/account/auth/password_reset', {'email': 'nobody@example.com'}, headers={})
    assert not sent.called
    token = lemmy_v4['person'].get_reset_password_token()
    call(lemmy_v4, 'post', '/account/auth/password_change', {'token': token, 'password': 'reset password here',
                                                             'password_verify': 'reset password here'}, headers={})
    assert refused(lemmy_v4, 'post', '/account/auth/password_change', {'token': token, 'password': 'x' * 9,
                                                                       'password_verify': 'x' * 9},
                   headers={}, status=404) == 'not_found'
    # The reset ended every token, the one the fixture issued a moment ago included, so a fresh login is needed.
    assert refused(lemmy_v4, 'get', '/account', status=401) == 'incorrect_login'
    fresh = call(lemmy_v4, 'post', '/account/auth/login', {'username_or_email': 'lemmyfour',
                                                           'password': 'reset password here'}, 'LoginResponse',
                 headers={})['jwt']
    body = call(lemmy_v4, 'put', '/account/auth/change_password', {
        'new_password': 'a new password here', 'new_password_verify': 'a new password here',
        'old_password': 'reset password here'}, 'LoginResponse', headers={'Authorization': f'Bearer {fresh}'})
    assert lemmy_v4['person'].check_password('a new password here') and body['jwt']


def test_the_emailed_check_and_its_resend(lemmy_v4):
    person = lemmy_v4['person']
    person.verified, person.verification_token, person.email = False, 'lemmyfourtoken', 'four@example.com'
    db.session.commit()
    with patch('app.auth.util.send_email_verification') as sent:
        for email in ('FOUR@example.com', 'nobody@example.com'):
            call(lemmy_v4, 'post', '/account/auth/resend_verification_email', {'email': email}, headers={})
    assert [call_.args[0].id for call_ in sent.call_args_list] == [person.id]
    with patch('app.auth.util.send_email_verification', side_effect=RuntimeError('down')):
        assert refused(lemmy_v4, 'post', '/account/auth/resend_verification_email', {'email': 'four@example.com'},
                       headers={}) == 'email_send_failed'
    assert refused(lemmy_v4, 'post', '/account/auth/resend_verification_email', {}, headers={}) == 'invalid_request'
    call(lemmy_v4, 'post', '/account/auth/verify_email', {'token': 'lemmyfourtoken'}, headers={})
    assert person.verified is True
    assert refused(lemmy_v4, 'post', '/account/auth/verify_email', {'token': 'lemmyfourtoken'}, headers={},
                   status=404) == 'not_found'


def test_two_factor_login_is_not_changed_by_a_token_alone(lemmy_v4):
    """Lemmy's generate and edit carry no password, so a stolen token could use them. They are refused; two-factor
    login is set up on the web.
    """
    assert refused(lemmy_v4, 'post', '/account/auth/totp/generate') == 'couldnt_generate_totp'
    assert refused(lemmy_v4, 'post', '/account/auth/totp/edit', {'totp_token': '123456', 'enabled': False}) in (
        'couldnt_update', 'couldnt_update_user')


def test_my_user_is_the_persons_own(lemmy_v4):
    person = lemmy_v4['person']
    person.default_sort, person.default_filter, person.default_comment_sort = 'top', 'popular', 'new'
    instance = make_instance('blockedfour.example', software='lemmy')
    db.session.add(InstanceBlock(user_id=person.id, instance_id=instance.id))
    db.session.commit()
    me = call(lemmy_v4, 'get', '/account', model='MyUserInfo')
    local = me['local_user_view']['local_user']
    assert (local['default_post_sort_type'], local['default_listing_type'], local['default_comment_sort_type']) == \
        ('top', 'all', 'new')
    assert [row['domain'] for row in me['instance_communities_blocks']] == ['blockedfour.example'] == \
        [row['domain'] for row in me['instance_persons_blocks']]
    assert refused(lemmy_v4, 'get', '/account', headers={}, status=401) == 'incorrect_login'


def test_settings_are_saved_under_lemmy_1_s_names(lemmy_v4):
    call(lemmy_v4, 'put', '/account/settings/save', {
        'default_post_sort_type': 'new', 'default_listing_type': 'local', 'default_comment_sort_type': 'old',
        'show_nsfw': False, 'bio': 'About me', 'theme': 'darkly', 'show_bot_accounts': False})
    person = db.session.get(User, lemmy_v4['person'].id)
    assert (person.default_sort, person.default_filter, person.default_comment_sort, person.about) == \
        ('new', 'local', 'old', 'About me')
    call(lemmy_v4, 'put', '/account/settings/save', {'bio': 'Only this'})
    assert db.session.get(User, lemmy_v4['person'].id).default_filter == 'local'
    assert refused(lemmy_v4, 'put', '/account/settings/save', {'default_post_sort_type': 'sideways'}) == \
        'invalid_request'


def test_the_settings_file_is_lemmy_1_s_and_imported_as_the_web_s(lemmy_v4):
    instance = make_instance('blockedfile.example', software='lemmy')
    db.session.add(InstanceBlock(user_id=lemmy_v4['person'].id, instance_id=instance.id))
    db.session.commit()
    exported = call(lemmy_v4, 'get', '/account/settings/export', model='UserSettingsBackup')
    assert exported['blocked_instances_communities'] == exported['blocked_instances_persons'] == \
        ['blockedfile.example']
    with patch('app.user.routes.import_settings_task') as task:
        call(lemmy_v4, 'post', '/account/settings/import', {**exported, 'blocked_instances_persons': ['b.example']})
    user_id, key = task.delay.call_args.args
    stored = json.loads(app_pkg.redis_client.get(key))
    assert user_id == lemmy_v4['person'].id and stored['blocked_instances'] == ['b.example', 'blockedfile.example']
    assert 'blocked_instances_communities' not in stored and stored['followed_communities'] == []
    with patch('app.user.routes.import_settings_task') as task:
        call(lemmy_v4, 'post', '/account/settings/import', {'saved_posts': ['https://x.example/post/1']})
    assert json.loads(app_pkg.redis_client.get(task.delay.call_args.args[1])) == \
        {'saved_posts': ['https://x.example/post/1']}
    assert refused(lemmy_v4, 'post', '/account/settings/import', []) == 'invalid_request'


def test_the_account_is_deleted_after_its_password(lemmy_v4):
    assert refused(lemmy_v4, 'delete', '/account', {'password': 'wrong', 'delete_content': True},
                   status=401) == 'incorrect_login'
    with patch('app.user.routes.send_deletion_requests'):
        call(lemmy_v4, 'delete', '/account', {'password': PASSWORD, 'delete_content': False})
    assert db.session.get(User, lemmy_v4['person'].id).banned is True


def test_the_small_things_lemmy_asks_of_an_account(lemmy_v4):
    call(lemmy_v4, 'get', '/account/validate_auth')
    assert call(lemmy_v4, 'get', '/account/login/list', model='ListLoginsResponse') == {'logins': []}
    call(lemmy_v4, 'post', '/account/donation_dialog_shown')
    assert call(lemmy_v4, 'get', '/account/invite/list', model='PagedResponse<LocalUserInvite>') == {'items': []}
    for method in ('post', 'delete'):
        assert refused(lemmy_v4, method, '/account/invite', {}) == 'not_supported'
    for method, path in (('get', '/account/login/list'), ('post', '/account/donation_dialog_shown'),
                         ('get', '/account/invite/list'), ('post', '/account/invite')):
        assert refused(lemmy_v4, method, path, headers={}, status=401) == 'incorrect_login'


def test_the_unread_counts(lemmy_v4):
    body = call(lemmy_v4, 'get', '/account/unread_counts', model='UnreadCountsResponse')
    assert body == {'notification_count': 0, 'report_count': 0, 'pending_follow_count': 0,
                    'registration_application_count': 0}


def test_blocks(lemmy_v4):
    other, community = make_user(None, 'lemmyfourblocked', local=True), make_community('lemmyfourblocked')
    instance = make_instance('blockfour.example', software='lemmy')
    body = call(lemmy_v4, 'post', '/account/block/person', {'person_id': other.id, 'block': True}, 'PersonResponse')
    assert body['person_view']['person']['id'] == other.id
    body = call(lemmy_v4, 'post', '/account/block/community', {'community_id': community.id, 'block': True},
                'CommunityResponse')
    assert body['community_view']['community_actions']['blocked_at']
    for path in ('/account/block/instance/communities', '/account/block/instance/persons'):
        call(lemmy_v4, 'post', path, {'instance_id': instance.id, 'block': True})
        assert InstanceBlock.query.filter_by(user_id=lemmy_v4['person'].id, instance_id=instance.id).count() == 1
    call(lemmy_v4, 'post', '/account/block/instance/persons', {'instance_id': instance.id, 'block': False})
    assert InstanceBlock.query.filter_by(user_id=lemmy_v4['person'].id).count() == 0
    assert refused(lemmy_v4, 'post', '/account/block/instance/persons', {'instance_id': 99999, 'block': True},
                   status=404) == 'not_found'
    assert db.session.get(Instance, instance.id) is not None


def _upload(person, name='cat.png'):
    """A stored image that belongs to `person`."""
    stored = File(file_name=name, source_url=f'https://test.piefed.local/static/media/{name}')
    db.session.add(stored)
    db.session.commit()
    db.session.execute(user_file.insert().values(user_id=person.id, file_id=stored.id))
    db.session.commit()
    return stored


def test_the_persons_uploads_are_listed_and_deleted(lemmy_v4):
    _upload(lemmy_v4['person'])
    other = _upload(make_user(None, 'lemmyfourother', local=True), 'dog.png')
    body = call(lemmy_v4, 'get', '/account/media/list', model='PagedResponse<LocalImageView>')
    assert [image['person']['id'] for image in body['items']] == [lemmy_v4['person'].id]
    alias = body['items'][0]['local_image']['pictrs_alias']
    with patch('app.models.File.delete_from_disk'):
        assert refused(lemmy_v4, 'delete', '/account/media', {'filename': pictrs.signed(other.source_url)},
                       status=404) == 'not_found'
        assert refused(lemmy_v4, 'delete', '/account/media', {'filename': 'forged'}, status=404) == 'not_found'
        call(lemmy_v4, 'delete', '/account/media', {'filename': alias})
    assert call(lemmy_v4, 'get', '/account/media/list', model='PagedResponse<LocalImageView>') == {'items': []}


@pytest.mark.parametrize('path, setting', [('/account/avatar', 'avatar'), ('/account/banner', 'cover')])
def test_the_avatar_and_banner_are_set_and_removed(lemmy_v4, path, setting, monkeypatch):
    url = 'https://test.piefed.local/static/media/face.png'
    monkeypatch.setattr('app.lemmy.pictrs.post_upload_image', lambda auth, image: {'url': url})
    with patch('app.lemmy.v4.account.put_user_save_user_settings') as saved:
        response = lemmy_v4['client'].post(f'/api/v4{path}', headers=lemmy_v4['headers'],
                                           data={'images[]': (open(__file__, 'rb'), 'face.png')},
                                           content_type='multipart/form-data')
        assert response.status_code == 200, response.get_data(as_text=True)
        assert response.get_json() == {'image_url': url, 'filename': pictrs.signed(url)}
        assert saved.call_args.args[1] == {setting: url}
        call(lemmy_v4, 'delete', path)
        assert saved.call_args.args[1] == {setting: None}
    assert refused(lemmy_v4, 'post', path, {}) == 'invalid_request'
