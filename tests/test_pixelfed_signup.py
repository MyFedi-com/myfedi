"""Pixelfed's in-app sign-up (app.main.app_signup, app.shared.signup_code).

A web step mails a six-digit code, kept only as an HMAC, short-lived, with an attempt cap and limits per address and
per IP. The app checks the code (POST /api/auth/app-code-verify), then sends it with the account's details (POST
/api/auth/onboarding), which makes the account under the web form's rules. A token is given only to an account that
may sign in now.
"""
import hmac
import re
from unittest.mock import patch

import pytest
from werkzeug.exceptions import TooManyRequests

import app as app_pkg
from app import db, limiter
from app.models import OAuthToken, User, UserRegistration
from app.oauth_server import tokens
from app.shared import signup_code
from app.utils import set_setting

ADDRESS = 'newcomer@example.com'
PASSWORD = 'a long enough password'
AWAY = {'REMOTE_ADDR': '203.0.113.31'}


@pytest.fixture
def world(app, api_baseline):
    """An open site with every mail and account-setup step replaced; `sent` holds the code mails. The codes and
    counters it leaves in Redis are deleted afterwards.
    """
    _open(api_baseline.site)
    sent = []
    with patch('app.shared.signup_code.send_email', side_effect=lambda *args, **kwargs: sent.append(kwargs)), \
            patch('app.auth.util.finalize_user_setup'), patch('app.auth.util.sync_user_with_ldap'), \
            patch('app.auth.util.handle_abandoned_open_instance'), \
            patch('app.auth.util.send_email_verification') as verification:
        yield {'client': app.test_client(), 'site': api_baseline.site, 'sent': sent, 'verification': verification}
    for key in app_pkg.redis_client.keys('signup-*'):
        app_pkg.redis_client.delete(key)


def _open(site, mode='Open', question='', private=False):
    site.registration_mode, site.application_question, site.private_instance = mode, question, private
    db.session.commit()
    set_setting('captcha_enabled', False)
    set_setting('email_verification', True)


def _ask(world, address=ADDRESS, path='/i/app-email-verify', environ=None, **fields):
    """Submit the web step for `address`, which mails a code."""
    return world['client'].post(path, data={'email': address, **fields}, environ_base=environ or {})


def _code(world) -> str:
    """The code in the last mail sent."""
    return re.search(r'\b(\d{6})\b', world['sent'][-1]['text_body']).group(1)


def _verify(world, code, address=ADDRESS, environ=None):
    return world['client'].post('/api/auth/app-code-verify', json={'email': address, 'verify_code': code},
                                environ_base=environ or {})


def _onboard(world, code, address=ADDRESS, **extra):
    fields = {'email': address, 'verify_code': code, 'username': 'newcomer', 'name': 'New Comer',
              'password': PASSWORD, **extra}
    return world['client'].post('/api/auth/onboarding', json=fields)


def _wrong(code: str) -> str:
    """A well-formed code that is not `code`."""
    return '000000' if code != '000000' else '111111'


def test_the_web_step_mails_a_code_and_links_back_to_the_app_without_redirecting(world):
    page = world['client'].get('/i/app-email-verify')
    assert page.status_code == 200 and 'name="email"' in page.get_data(as_text=True)
    response = _ask(world, ' NewComer@Example.com ')
    assert response.status_code == 200  # not a redirect, although the page links to the app's own scheme
    body = response.get_data(as_text=True)
    assert 'pixelfed://verifyEmail?status=success&amp;email=newcomer%40example.com&amp;expires_in=900' in body, body[body.find('app_return') - 200:body.find('app_return') + 300]
    (mail,) = world['sent']
    assert mail['recipients'] == [ADDRESS] and re.search(r'\b\d{6}\b', mail['text_body'])


def test_the_code_is_kept_only_as_a_digest(world):
    _ask(world)
    code = _code(world)
    stored = app_pkg.redis_client.hgetall(signup_code._key(ADDRESS, 'code'))
    flat = ''.join(part.decode() if isinstance(part, bytes) else str(part) for item in stored.items() for part in item)
    assert stored and code not in flat
    assert 0 < app_pkg.redis_client.ttl(signup_code._key(ADDRESS, 'code')) <= signup_code.CODE_SECONDS


def test_the_resend_page_takes_the_address_and_a_new_code_ends_the_old(world):
    page = world['client'].get('/i/app-email-resend?email=newcomer%40example.com')
    assert 'value="newcomer@example.com"' in page.get_data(as_text=True)
    _ask(world)
    first = _code(world)
    _ask(world, path='/i/app-email-resend')
    second = _code(world)
    if first != second:
        assert _verify(world, first).get_json() == {'status': 'error'}
    assert _verify(world, second).get_json() == {'status': 'success'}


def test_an_address_gets_at_most_five_codes_a_day(world):
    for _ in range(signup_code.MAX_SENDS):
        assert 'pixelfed://' in _ask(world).get_data(as_text=True)
    refused = _ask(world).get_data(as_text=True)
    assert 'Too many codes' in refused and len(world['sent']) == signup_code.MAX_SENDS


def test_the_honeypot_sends_nothing_and_says_nothing(world):
    response = _ask(world, hp_field='a bot')
    assert 'pixelfed://' in response.get_data(as_text=True) and world['sent'] == []


def test_a_bad_address_is_the_forms_refusal(world):
    response = _ask(world, 'not an address')
    assert response.status_code == 200 and world['sent'] == [] and 'pixelfed://' not in response.get_data(as_text=True)


def test_the_captcha_is_asked_when_the_web_form_asks_it(world):
    set_setting('captcha_enabled', True)
    set_setting('captcha_kind', 'image')
    assert 'name="captcha' in world['client'].get('/i/app-email-verify').get_data(as_text=True)
    assert 'pixelfed://' not in _ask(world).get_data(as_text=True)   # without it, nothing is sent
    assert world['sent'] == []
    set_setting('captcha_kind', 'proof')  # the web form's own step, not offered here
    assert world['client'].get('/i/app-email-verify').status_code == 404


@pytest.mark.parametrize('mode, question', [('Closed', ''), ('RequireApplication', ''), ('ReferralCode', '')])
def test_not_offered_where_the_web_form_takes_no_sign_ups(world, mode, question):
    _open(world['site'], mode, question)
    assert world['client'].get('/i/app-email-verify').status_code == 404
    assert _verify(world, '123456').status_code == 404
    assert _onboard(world, '123456').status_code == 404
    config = world['client'].get('/api/v2.1/config').get_json()
    assert config['signup']['mobile_registration'] is False


def test_not_offered_on_a_domain_closed_to_sign_ups(world, monkeypatch):
    monkeypatch.setattr('app.shared.signup_code.signup_open_to', lambda storefront, referral: False)
    assert world['client'].get('/i/app-email-verify').status_code == 404


def test_a_private_instance_offers_it_as_it_offers_its_sign_up_form(world):
    _open(world['site'], private=True)
    assert world['client'].get('/i/app-email-verify').status_code == 200
    assert world['client'].get('/api/v2.1/config').get_json()['signup']['mobile_registration'] is True


def test_someone_signed_in_does_not_sign_up_again(world, api_baseline):
    registered, _secret = tokens.register_app('Pixelfed', ['pixelfed://login'], 'read', None)
    access, _refresh = tokens.issue_token(registered, api_baseline.user1, 'read')
    for headers in ({'Authorization': f'Bearer {access}'}, {'Authorization': f'bearer {access}'}):
        assert world['client'].post('/api/auth/app-code-verify', json={}, headers=headers).status_code == 404
        assert world['client'].post('/api/auth/onboarding', json={}, headers=headers).status_code == 404


def test_the_right_code_checks_out_and_a_wrong_one_does_not(world):
    _ask(world)
    code = _code(world)
    assert _verify(world, _wrong(code)).get_json() == {'status': 'error'}
    assert _verify(world, code).get_json() == {'status': 'success'}
    assert _verify(world, code, address='someone@example.com').get_json() == {'status': 'error'}


def test_the_comparison_is_constant_time(world):
    _ask(world)
    with patch('app.shared.signup_code.hmac.compare_digest', wraps=hmac.compare_digest) as compared:
        _verify(world, _code(world))
    assert compared.called


def test_the_attempts_are_capped_and_the_code_then_ends(world):
    _ask(world)
    code = _code(world)
    for _ in range(signup_code.MAX_ATTEMPTS):
        assert _verify(world, _wrong(code)).get_json()['status'] == 'error'
    locked = _verify(world, code)
    assert locked.status_code == 429 and 'Too many' in locked.get_json()['message']
    assert _verify(world, code).get_json() == {'status': 'error'}   # gone: a new one must be sent
    assert _onboard(world, code).get_json()['code'] == 'invalid_code'


def test_an_expired_code_does_not_check_out(world):
    _ask(world)
    code = _code(world)
    app_pkg.redis_client.delete(signup_code._key(ADDRESS, 'code'))   # what its expiry leaves
    assert _verify(world, code).get_json() == {'status': 'error'}


@pytest.mark.parametrize('fields', [{'email': 'nobody', 'verify_code': '123456'},
                                    {'email': ADDRESS, 'verify_code': '12345'},
                                    {'email': ADDRESS, 'verify_code': 'abcdef'}, {}])
def test_a_malformed_check_is_laravels_validation_answer(world, fields):
    response = world['client'].post('/api/auth/app-code-verify', json=fields)
    assert response.status_code == 422 and response.get_json()['errors']


def test_onboarding_makes_a_verified_account_and_a_token_of_its_own_client(world):
    _ask(world)
    code = _code(world)
    body = _onboard(world, code).get_json()
    assert body['status'] == 'success', body
    person = User.query.filter_by(user_name='newcomer').one()
    assert person.verified is True and person.email == ADDRESS and person.title == 'New Comer'
    world['verification'].assert_not_called()   # the code was the address's check: no link mailed as well
    assert body['client_id'] and body['client_secret'] and body['refresh_token'] and body['scope'] == \
        ['read', 'write', 'follow', 'push']
    assert body['user'] == {'pid': str(person.id), 'username': 'newcomer'} and body['account']['id'] == str(person.id)
    me = world['client'].get('/api/v1/accounts/verify_credentials',
                             headers={'Authorization': f"Bearer {body['access_token']}"})
    assert me.status_code == 200 and me.get_json()['username'] == 'newcomer'
    assert _onboard(world, code).get_json()['code'] == 'invalid_code'   # spent


def test_onboarding_with_the_apps_own_client(world):
    registered, secret = tokens.register_app('Pixelfed', ['pixelfed://login'], 'read write follow push', None)
    _ask(world)
    code = _code(world)
    assert _onboard(world, code, client_id=registered.client_id, client_secret='wrong').status_code == 401
    assert _onboard(world, code, client_id=registered.client_id, client_secret=secret,
                    scope='read admin:read').status_code == 422
    assert _onboard(world, code, client_id=registered.client_id, client_secret=secret,
                    scope='read profile').status_code == 422   # more than the app registered
    assert _onboard(world, code, client_id='nobody', client_secret=secret).status_code == 401
    body = _onboard(world, code, client_id=registered.client_id, client_secret=secret, scope='read+write').get_json()
    assert body['status'] == 'success' and body['scope'] == ['read', 'write'] and 'client_secret' not in body
    assert OAuthToken.query.filter_by(app_id=registered.id).count() == 1


def test_the_web_forms_refusal_keeps_the_code_for_another_try(world, api_baseline):
    _ask(world)
    code = _code(world)
    taken = _onboard(world, code, username=api_baseline.user1.user_name)
    assert taken.status_code == 422 and taken.get_json()['errors']
    assert _onboard(world, code, name='x' * 51).status_code == 422
    assert _onboard(world, code, password='short').status_code == 422
    assert _onboard(world, code).get_json()['status'] == 'success'


def test_onboarding_refuses_a_malformed_code_and_a_used_up_one(world):
    assert _onboard(world, 'abc').status_code == 422
    _ask(world)
    code = _code(world)
    for _ in range(signup_code.MAX_ATTEMPTS):
        _verify(world, _wrong(code))
    locked = _onboard(world, code)
    assert locked.status_code == 429 and locked.get_json()['code'] == 'locked'


def test_a_name_is_optional_and_the_limiters_429_stays_a_429(world):
    _ask(world)
    code = _code(world)
    with patch('app.mastodon.pixelfed_signup.register_user_from_api', side_effect=TooManyRequests()):
        assert _onboard(world, code).status_code == 429
    body = _onboard(world, code, name='').get_json()
    assert body['status'] == 'success'
    person = User.query.filter_by(user_name='newcomer').one()
    assert person.title == 'newcomer'


def test_an_application_is_made_and_no_token_given_until_approval(world):
    _open(world['site'], 'RequireApplication', 'Why join?')
    page = world['client'].get('/i/app-email-verify').get_data(as_text=True)
    assert 'name="question"' in page
    assert 'pixelfed://' not in _ask(world).get_data(as_text=True)   # the answer is required, as on the web
    _ask(world, question='I like pie')
    body = _onboard(world, _code(world)).get_json()
    assert body['status'] == 'error' and body['code'] == 'account_created_token_failed' and 'access_token' not in body
    person = User.query.filter_by(user_name='newcomer').one()
    application = UserRegistration.query.filter_by(user_id=person.id).one()
    assert application.answer == 'I like pie' and application.status == 0
    assert OAuthToken.query.filter_by(user_id=person.id).count() == 0


def test_an_account_banned_at_birth_gets_no_token(world, monkeypatch):
    monkeypatch.setattr('app.auth.util.user_ip_banned', lambda: True)
    _ask(world)
    body = _onboard(world, _code(world)).get_json()
    assert body['code'] == 'account_created_token_failed'
    assert OAuthToken.query.count() == 0


@pytest.fixture
def limited(onion_guard_limits_limited_app, api_baseline):
    """A client of the app with the rate limiter on, its counters cleared before and after."""
    _open(api_baseline.site)
    with onion_guard_limits_limited_app.app_context():
        limiter.reset()
        limiter.enabled = True
        try:
            with patch('app.shared.signup_code.send_email'):
                yield onion_guard_limits_limited_app.test_client()
        finally:
            limiter.reset()
            limiter.enabled = False
            for key in app_pkg.redis_client.keys('signup-*'):
                app_pkg.redis_client.delete(key)


def test_sending_is_limited_per_ip_more_strictly_than_the_web_form(limited):
    statuses = [limited.post('/i/app-email-verify', data={'email': f'n{index}@example.com'},
                             environ_base=AWAY).status_code for index in range(4)]
    assert statuses == [200, 200, 200, 429]


def test_checking_is_limited_per_ip(limited):
    statuses = [limited.post('/api/auth/app-code-verify', json={'email': ADDRESS, 'verify_code': '123456'},
                             environ_base=AWAY).status_code for _ in range(11)]
    assert statuses == [200] * 10 + [429]
