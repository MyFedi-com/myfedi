"""Signing up, the emailed check and a password reset from PeerTube's app: the web form's rules, no token at sign-up,
the config saying what the registration mode says, and requests for a new check or a reset, which answer alike whether
or not the address has an account.
"""
from unittest.mock import patch

import pytest

from app import db
from app.models import User, UserRegistration
from app.utils import set_setting
from tests.factories import make_user

PASSWORD = 'correct horse battery'


@pytest.fixture
def world(app, api_baseline):
    site = api_baseline.site
    site.registration_mode, site.application_question, site.private_instance, site.tos_url = 'Open', '', False, None
    db.session.commit()
    set_setting('captcha_enabled', False)
    set_setting('email_verification', False)
    return {'site': site, 'client': app.test_client()}


def _post(world, path, **kwargs):
    return world['client'].post(path, **kwargs)


def _sign_up(world, name, path='/api/v1/users/register', **extra):
    """Register from the app, without the key generation, mail and other side effects of a new account."""
    fields = {'username': name, 'email': f'{name}@example.com', 'password': PASSWORD, **extra}
    with patch('app.auth.util.finalize_user_setup'), patch('app.auth.util.sync_user_with_ldap'), \
            patch('app.auth.util.handle_abandoned_open_instance'), patch('app.auth.util.send_email_verification'):
        return _post(world, path, json=fields)


def _config(world):
    return world['client'].get('/api/v1/config').get_json()['signup']


def test_the_config_offers_sign_up_where_the_web_form_is_open(world):
    assert _config(world) == {'allowed': True, 'allowedForCurrentIP': True, 'requiresApproval': False,
                              'requiresEmailVerification': False, 'minimumAge': 16}
    set_setting('email_verification', True)
    assert _config(world)['requiresEmailVerification'] is True


@pytest.mark.parametrize('mode, question, captcha, allowed', [
    ('Closed', '', False, False), ('RequireApplication', '', False, False),
    ('RequireApplication', 'Why?', False, True), ('Open', '', True, False), ('ReferralCode', '', False, False)])
def test_the_config_offers_sign_up_only_where_an_app_can_complete_it(world, mode, question, captcha, allowed):
    world['site'].registration_mode, world['site'].application_question = mode, question
    db.session.commit()
    set_setting('captcha_enabled', captcha)
    signup = _config(world)
    assert signup['allowed'] is allowed and signup['requiresApproval'] is (mode == 'RequireApplication')


def test_the_config_offers_no_sign_up_on_an_onion(world, monkeypatch):
    monkeypatch.setattr('app.peertube.signup.is_onion_request', lambda: True)
    assert _config(world)['allowed'] is False


def test_signing_up_makes_the_account_and_issues_no_token(world):
    response = _sign_up(world, 'ptsignup')
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json() == {'state': {'id': 3, 'label': 'Accepted'}}
    assert 'access_token' not in response.get_json()
    assert User.query.filter_by(user_name='ptsignup').one().verified is True


def test_an_account_whose_address_must_be_checked_is_made_unverified(world):
    set_setting('email_verification', True)
    assert _sign_up(world, 'ptunchecked').get_json()['state']['id'] == 3
    assert User.query.filter_by(user_name='ptunchecked').one().verified is False


def test_register_is_refused_where_an_application_is_needed(world):
    world['site'].registration_mode, world['site'].application_question = 'RequireApplication', 'Why join?'
    db.session.commit()
    response = _sign_up(world, 'ptneedsapp')
    assert response.status_code == 403 and response.get_json()['code'] == 'forbidden'
    assert User.query.filter_by(user_name='ptneedsapp').first() is None


def test_an_application_waits_for_the_admins(world):
    world['site'].registration_mode, world['site'].application_question = 'RequireApplication', 'Why join?'
    db.session.commit()
    path = '/api/v1/users/registrations/request'
    assert _sign_up(world, 'ptnoreason', path=path).status_code == 400
    assert _sign_up(world, 'ptnoreason', path=path, registrationReason='  ').status_code == 400
    response = _sign_up(world, 'ptapplies', path=path, registrationReason='I like pie')
    assert response.status_code == 200 and response.get_json() == {'state': {'id': 1, 'label': 'Pending'}}
    person = User.query.filter_by(user_name='ptapplies').one()
    assert UserRegistration.query.filter_by(user_id=person.id).one().answer == 'I like pie'


def test_an_application_is_refused_where_none_is_needed(world):
    response = _sign_up(world, 'ptopenapp', path='/api/v1/users/registrations/request', registrationReason='x')
    assert response.status_code == 400 and 'not enabled' in response.get_json()['detail']


def test_sign_up_follows_the_web_forms_rules(world):
    short = _sign_up(world, 'ptshort', password='x')
    assert short.status_code == 400 and short.get_json()['code'] == 'invalid_request'
    assert _sign_up(world, 7).status_code == 400   # not text, so no name at all
    world['site'].registration_mode = 'Closed'
    db.session.commit()
    closed = _sign_up(world, 'ptclosed')
    assert closed.status_code == 403 and 'not enabled' in closed.get_json()['detail']


def test_sign_up_takes_a_form_too_and_is_open_on_a_private_instance(world):
    world['site'].private_instance = True
    db.session.commit()
    with patch('app.auth.util.finalize_user_setup'), patch('app.auth.util.sync_user_with_ldap'), \
            patch('app.auth.util.handle_abandoned_open_instance'):
        response = _post(world, '/api/v1/users/register',
                         data={'username': 'ptformsign', 'email': 'ptformsign@example.com', 'password': PASSWORD})
    assert response.status_code == 200, response.get_data(as_text=True)


def test_resending_the_check_answers_alike_whoever_has_the_address(world):
    person = make_user(None, 'ptresend', local=True)
    person.email, person.verified = 'ptresend@example.com', False
    db.session.commit()
    with patch('app.auth.util.send_email_verification') as sent:
        for path in ('/api/v1/users/ask-send-verify-email', '/api/v1/users/registrations/ask-send-verify-email'):
            assert _post(world, path, json={'email': 'ptresend@example.com'}).status_code == 204
            assert _post(world, path, json={'email': 'nobody@example.com'}).status_code == 204
    assert sent.call_count == 2
    assert _post(world, '/api/v1/users/ask-send-verify-email', json={}).status_code == 400


def test_a_failed_send_is_a_503(world, monkeypatch):
    def fail(_email):
        raise RuntimeError('smtp down')
    monkeypatch.setattr('app.peertube.signup.verification_resent', fail)
    monkeypatch.setattr('app.peertube.signup.password_reset_requested', fail)
    assert _post(world, '/api/v1/users/ask-send-verify-email', json={'email': 'a@example.com'}).status_code == 503
    assert _post(world, '/api/v1/users/ask-reset-password', json={'email': 'a@example.com'}).status_code == 503


def _unchecked(name):
    person = make_user(None, name, local=True)
    person.verified, person.verification_token = False, 'secrettoken1234'
    db.session.commit()
    return person


def test_the_emailed_check_verifies_the_account_it_names(world):
    person = _unchecked('ptverify')
    path = f'/api/v1/users/{person.id}/verify-email'
    with patch('app.auth.util.finalize_user_setup'):
        assert _post(world, path, json={'verificationString': 'wrong'}).status_code == 403
        assert db.session.get(User, person.id).verified is False
        assert _post(world, path, json={'verificationString': 'secrettoken1234'}).status_code == 204
        assert db.session.get(User, person.id).verified is True
        # confirm_email made a new token, so the check cannot be used twice
        assert _post(world, path, json={'verificationString': 'secrettoken1234'}).status_code == 403


def test_the_check_by_registration_names_its_account(world):
    person = _unchecked('ptverifyreg')
    application = UserRegistration(user_id=person.id, answer='x', status=-1)
    db.session.add(application)
    db.session.commit()
    with patch('app.auth.util.finalize_user_setup'), patch('app.auth.util.notify_admins_of_registration'):
        response = _post(world, f'/api/v1/users/registrations/{application.id}/verify-email',
                         json={'verificationString': 'secrettoken1234'})
    assert response.status_code == 204 and db.session.get(User, person.id).verified is True
    assert _post(world, '/api/v1/users/registrations/999999/verify-email',
                 json={'verificationString': 'secrettoken1234'}).status_code == 403


@pytest.mark.parametrize('state', ['banned', 'unpaid', 'remote', 'deleted', 'no-token', 'empty'])
def test_the_check_is_refused_alike_for_an_account_that_may_not_take_it(world, state):
    person = _unchecked(f'ptcheck{state.replace("-", "")}')
    sent = 'secrettoken1234'
    if state == 'banned':
        person.banned = True
    elif state == 'unpaid':
        person.registration_pending_since = person.created
    elif state == 'remote':
        person.ap_id = 'someone@peer.example'
    elif state == 'deleted':
        person.deleted = True
    elif state == 'no-token':
        person.verification_token = None
    else:
        sent = ''
    db.session.commit()
    response = _post(world, f'/api/v1/users/{person.id}/verify-email', json={'verificationString': sent})
    assert response.status_code == 403 and db.session.get(User, person.id).verified is False


def test_a_reset_is_asked_and_answered_alike(world):
    person = make_user(None, 'ptreset', local=True)
    person.email = 'ptreset@example.com'
    db.session.commit()
    with patch('app.auth.util.send_password_reset_email') as sent:
        assert _post(world, '/api/v1/users/ask-reset-password', json={'email': 'ptreset@example.com'}).status_code == 204
        assert _post(world, '/api/v1/users/ask-reset-password', json={'email': 'no@example.com'}).status_code == 204
    assert sent.call_count == 1
    assert _post(world, '/api/v1/users/ask-reset-password', json={'email': 5}).status_code == 400


def test_a_verified_accounts_check_is_taken_and_changes_nothing(world):
    person = _unchecked('ptalready')
    person.verified = True
    db.session.commit()
    with patch('app.peertube.signup.confirm_email') as confirmed:
        response = _post(world, f'/api/v1/users/{person.id}/verify-email', json={'verificationString': 'secrettoken1234'})
    assert response.status_code == 204 and not confirmed.called
