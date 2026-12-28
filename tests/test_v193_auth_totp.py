"""The second factor: setting up, confirming and removing TOTP on the Security page, the /auth/login/totp
step after a password login, and the trusted-device cookie that skips that step.
"""
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

from unittest.mock import patch

import pyotp
import pytest
from werkzeug.exceptions import TooManyRequests
from flask import g, url_for

from app import db
from app.models import Site, User, UserTotpSecret, UserTrustedDevice
from app.utils import utcnow
from tests.factories import make_instance, make_user
from tests.v193_helpers import csrf, logged_in

pytestmark = pytest.mark.usefixtures('site')

PASSWORD = 'a-good-password'
DOMAIN = 'test.piefed.local'   # SERVER_NAME in .env.test: the test client keeps cookies per domain


@pytest.fixture
def person(app, db_session):
    """A verified local member with a password, on an open site. User 1 is taken by another account."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    site.registration_mode = 'Open'
    db.session.commit()
    local = make_instance('test.piefed.local', software='piefed')
    assert make_user(local, 'founder', local=True).id == 1
    user = make_user(local, 'person', local=True, with_keys=True)
    user.email = 'person@example.com'
    user.verified = True
    user.finished_onboarding = True
    user.set_password(PASSWORD)
    db.session.commit()
    return user


@pytest.fixture
def other(person):
    user = make_user(person.instance, 'other', local=True)
    db.session.commit()
    return user


def add_secret(user, secret=None):
    """Give `user` a TOTP secret. Returns its row and the secret in the clear."""
    secret = secret or pyotp.random_base32()
    row = UserTotpSecret(user_id=user.id)
    row.set_secret(secret)
    db.session.add(row)
    db.session.commit()
    return row, secret


def add_device(user, token='tok-' + 'a' * 20, expires_at=None):
    device = UserTrustedDevice(user_id=user.id, token=token, user_agent='Mozilla iPhone',
                               expires_at=expires_at if expires_at is not None else utcnow() + timedelta(days=30))
    db.session.add(device)
    db.session.commit()
    return device


def password_login(client, name='person', password=PASSWORD, next_page=None):
    return client.post('/auth/login', query_string={'next': next_page} if next_page else None,
                       data={'user_name': name, 'password': password, 'timezone': 'UTC', 'submit': 'Log In'})


def session_user(client):
    """Who is signed in, and who has passed the password step and still owes a code."""
    with client.session_transaction() as sess:
        user_id = sess.get('_user_id')
        return (None if user_id is None else str(user_id)), sess.get('totp_login_user_id')


def test_setup_page_keeps_one_pending_secret_across_reloads(app, person):
    client = logged_in(app, person)
    first = client.get('/user/totp/setup')
    with client.session_transaction() as sess:
        secret = sess['totp_pending_secret']
    second = client.get('/user/totp/setup')
    assert first.status_code == second.status_code == 200
    assert secret in first.get_data(as_text=True) and secret in second.get_data(as_text=True)
    assert 'data:image/png;base64,' in first.get_data(as_text=True)
    with client.session_transaction() as sess:
        assert sess['totp_pending_secret'] == secret
    assert person.totp_secrets.count() == 0


def test_a_right_code_enables_totp_with_the_pending_secret_encrypted(app, person):
    client = logged_in(app, person)
    client.get('/user/totp/setup')
    with client.session_transaction() as sess:
        secret = sess['totp_pending_secret']

    response = client.post('/user/totp/setup', data={'code': pyotp.TOTP(secret).now(),
                                                     'csrf_token': csrf(app, client)})

    assert response.status_code == 302 and response.headers['Location'].endswith('/user/passkeys')
    row, = UserTotpSecret.query.filter_by(user_id=person.id).all()
    assert row.totp_secret != secret and row.get_secret() == secret
    with client.session_transaction() as sess:
        assert 'totp_pending_secret' not in sess
        assert any('enabled' in message for _, message in sess['_flashes'])


def test_a_wrong_code_enables_nothing_and_keeps_the_pending_secret(app, person):
    client = logged_in(app, person)
    client.get('/user/totp/setup')
    with client.session_transaction() as sess:
        secret = sess['totp_pending_secret']
    wrong = str((int(pyotp.TOTP(secret).now()) + 500000) % 1000000).zfill(6)

    response = client.post('/user/totp/setup', data={'code': wrong, 'csrf_token': csrf(app, client)})

    assert response.status_code == 302 and response.headers['Location'].endswith('/user/totp/setup')
    assert UserTotpSecret.query.count() == 0
    with client.session_transaction() as sess:
        assert sess['totp_pending_secret'] == secret
        assert ('error', 'Invalid code, please try again.') in sess['_flashes']


def test_a_malformed_code_redisplays_the_setup_page(app, person):
    client = logged_in(app, person)
    response = client.post('/user/totp/setup', data={'code': '12', 'csrf_token': csrf(app, client)})
    assert response.status_code == 200
    assert 'Set up two-factor authentication' in response.get_data(as_text=True)
    assert UserTotpSecret.query.count() == 0


def test_the_security_page_lists_secrets_and_trusted_devices(app, person):
    row, _secret = add_secret(person)
    device = add_device(person)
    response = logged_in(app, person).get('/user/passkeys')
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    with app.test_request_context():
        assert f'href="{url_for("user.user_totp_delete", totp_id=row.id)}"' in page
        assert f'data-url="{url_for("user.user_trusted_device_delete", device_id=device.id)}"' in page
    assert 'title="Mozilla iPhone"' in page


def test_deleting_your_own_secret_removes_it(app, person):
    row, secret = add_secret(person)
    client = logged_in(app, person)
    response = client.post(f'/user/totp/delete/{row.id}', data={'csrf_token': csrf(app, client), 'password': PASSWORD,
                                                                'code': pyotp.TOTP(secret).now()})
    assert response.status_code == 302 and response.headers['Location'].endswith('/user/passkeys')
    assert UserTotpSecret.query.count() == 0


def _not_now(secret) -> str:
    """A code that is wrong for `secret` now and in the periods around it."""
    totp = pyotp.TOTP(secret)
    return next(code for code in ('123456', '654321', '111111') if not totp.verify(code, valid_window=2))


@pytest.mark.parametrize('fields', ['none', 'password only', 'code only', 'wrong password', 'wrong code'])
def test_removing_two_factor_asks_the_password_and_a_code(app, person, fields):
    """A session left open on someone else's machine must not be enough to remove the second factor."""
    row, secret = add_secret(person)
    client = logged_in(app, person)
    code = pyotp.TOTP(secret).now()
    data = {'none': {}, 'password only': {'password': PASSWORD}, 'code only': {'code': code},
            'wrong password': {'password': 'not it', 'code': code},
            'wrong code': {'password': PASSWORD, 'code': _not_now(secret)}}[fields]
    response = client.post(f'/user/totp/delete/{row.id}', data={'csrf_token': csrf(app, client), **data})
    assert response.status_code in (200, 302)
    assert db.session.get(UserTotpSecret, row.id) is not None


def test_the_removal_page_asks_for_the_password_and_a_code(app, person):
    row, _secret = add_secret(person)
    page = logged_in(app, person).get(f'/user/totp/delete/{row.id}')
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert 'name="password"' in body and 'name="code"' in body  # CSRF: test_removal_needs_the_csrf_token
    listing = logged_in(app, person).get('/user/passkeys').get_data(as_text=True)
    assert f'/user/totp/delete/{row.id}' in listing


def test_the_limiters_429_stays_a_429(app, person):
    row, secret = add_secret(person)
    client = logged_in(app, person)
    with patch('app.shared.account.totp_secret_removed', side_effect=TooManyRequests()):
        response = client.post(f'/user/totp/delete/{row.id}', data={'csrf_token': csrf(app, client),
                                                                    'password': PASSWORD,
                                                                    'code': pyotp.TOTP(secret).now()})
    assert response.status_code == 429


def test_another_users_removal_page_is_not_found(app, person, other):
    row, _secret = add_secret(other)
    assert logged_in(app, person).get(f'/user/totp/delete/{row.id}').status_code == 404


def test_nobody_can_delete_another_users_secret(app, person, other):
    row, secret = add_secret(other)
    client = logged_in(app, person)
    response = client.post(f'/user/totp/delete/{row.id}', data={'csrf_token': csrf(app, client), 'password': PASSWORD,
                                                                'code': pyotp.TOTP(secret).now()})
    assert response.status_code == 404
    assert db.session.get(UserTotpSecret, row.id) is not None


def test_deleting_your_own_trusted_device_removes_it(app, person):
    device = add_device(person)
    client = logged_in(app, person)
    response = client.post(f'/user/trusted_device/delete/{device.id}', data={'csrf_token': csrf(app, client)})
    assert response.status_code == 302 and response.headers['Location'].endswith('/user/passkeys')
    assert UserTrustedDevice.query.count() == 0


def test_nobody_can_delete_another_users_trusted_device(app, person, other):
    device = add_device(other)
    client = logged_in(app, person)
    response = client.post(f'/user/trusted_device/delete/{device.id}', data={'csrf_token': csrf(app, client)})
    assert response.status_code == 302
    assert db.session.get(UserTrustedDevice, device.id) is not None


def test_removal_needs_the_csrf_token(app, person):
    row, _ = add_secret(person)
    response = logged_in(app, person).post(f'/user/totp/delete/{row.id}')
    assert response.status_code != 302 or not response.headers['Location'].endswith('/user/passkeys')
    assert db.session.get(UserTotpSecret, row.id) is not None


def test_a_right_password_with_totp_on_asks_for_the_code_and_does_not_log_in(app, person):
    add_secret(person)
    client = app.test_client()
    response = password_login(client, next_page='/somewhere')
    location = urlparse(response.headers['Location'])
    assert response.status_code == 302 and location.path == '/auth/login/totp'
    assert parse_qs(location.query) == {'next': ['/somewhere']}
    assert session_user(client) == (None, person.id)


def test_without_totp_the_password_alone_logs_in(app, person):
    client = app.test_client()
    response = password_login(client)
    assert response.status_code == 302 and '/auth/login/totp' not in response.headers['Location']
    assert session_user(client) == (str(person.id), None)


def test_a_trusted_device_cookie_skips_the_code(app, person):
    add_secret(person)
    device = add_device(person)
    client = app.test_client()
    client.set_cookie('trusted_device', device.token, domain=DOMAIN)
    response = password_login(client)
    assert response.status_code == 302 and '/auth/login/totp' not in response.headers['Location']
    assert session_user(client)[0] == str(person.id)
    assert db.session.get(UserTrustedDevice, device.id).last_used_at is not None


@pytest.mark.parametrize('case', ['expired', 'unknown token', 'another users device'])
def test_a_cookie_that_is_no_valid_trusted_device_still_asks_for_the_code(app, person, other, case):
    add_secret(person)
    if case == 'expired':
        device = add_device(person, expires_at=utcnow() - timedelta(minutes=1))
        token = device.token
    elif case == 'unknown token':
        add_device(person)
        token = 'not-a-token-we-issued'
    else:
        token = add_device(other).token
    client = app.test_client()
    client.set_cookie('trusted_device', token, domain=DOMAIN)
    response = password_login(client)
    assert urlparse(response.headers['Location']).path == '/auth/login/totp'
    assert session_user(client) == (None, person.id)
    assert UserTrustedDevice.query.filter(UserTrustedDevice.last_used_at.isnot(None)).count() == 0


def pending(app, user_id):
    """A client whose password login waits for a code."""
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['totp_login_user_id'] = user_id
    return client


def test_the_totp_page_without_a_pending_login_goes_to_login(app, person):
    response = app.test_client().get('/auth/login/totp')
    assert response.status_code == 302 and urlparse(response.headers['Location']).path == '/auth/login'


@pytest.mark.parametrize('case', ['missing', 'deleted', 'banned', 'no secrets'])
def test_the_totp_page_drops_a_pending_login_it_cannot_finish(app, person, case):
    user_id = person.id
    if case == 'missing':
        user_id = 9999
    elif case == 'deleted':
        add_secret(person)
        person.deleted = True
    elif case == 'banned':
        add_secret(person)
        person.banned = True
    db.session.commit()
    client = pending(app, user_id)
    response = client.get('/auth/login/totp')
    assert response.status_code == 302 and urlparse(response.headers['Location']).path == '/auth/login'
    assert session_user(client) == (None, None)


@pytest.fixture
def csrf_on(app, monkeypatch):
    """auth/totp_login.html renders form.csrf_token(), a field that exists only with CSRF on, as in production."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)


def test_the_totp_page_shows_the_code_form(app, person, csrf_on):
    add_secret(person)
    response = pending(app, person.id).get('/auth/login/totp')
    assert response.status_code == 200
    assert 'name="code"' in response.get_data(as_text=True)


def test_a_wrong_code_does_not_log_in_and_keeps_the_pending_login(app, person, csrf_on):
    _, secret = add_secret(person)
    client = pending(app, person.id)
    wrong = str((int(pyotp.TOTP(secret).now()) + 500000) % 1000000).zfill(6)
    response = client.post('/auth/login/totp', data={'code': wrong, 'csrf_token': csrf(app, client)})
    assert response.status_code == 200
    assert 'Invalid code, please try again.' in response.get_data(as_text=True)
    assert session_user(client) == (None, person.id)
    assert UserTotpSecret.query.filter(UserTotpSecret.last_used_at.isnot(None)).count() == 0


def test_a_code_from_any_of_the_users_secrets_logs_in_and_goes_to_next(app, person):
    first, _ = add_secret(person)
    second, secret = add_secret(person)
    client = pending(app, person.id)
    response = client.post('/auth/login/totp', query_string={'next': '/somewhere'},
                           data={'code': pyotp.TOTP(secret).now()})
    assert response.status_code == 302 and response.headers['Location'] == '/somewhere'
    assert session_user(client) == (str(person.id), None)
    assert db.session.get(UserTotpSecret, second.id).last_used_at is not None
    assert db.session.get(UserTotpSecret, first.id).last_used_at is None
    assert UserTrustedDevice.query.count() == 0
    assert 'trusted_device' not in response.headers.get('Set-Cookie', '')
    assert client.get_cookie('low_bandwidth', domain=DOMAIN) is not None


def test_an_off_site_next_is_ignored(app, person):
    _, secret = add_secret(person)
    client = pending(app, person.id)
    response = client.post('/auth/login/totp', query_string={'next': 'https://evil.example/'},
                           data={'code': pyotp.TOTP(secret).now()})
    assert response.status_code == 302 and 'evil.example' not in response.headers['Location']


def test_trusting_the_device_stores_it_and_sets_its_cookie(app, person):
    _, secret = add_secret(person)
    client = pending(app, person.id)
    response = client.post('/auth/login/totp', data={'code': pyotp.TOTP(secret).now(), 'trust_device': 'y'},
                           headers={'User-Agent': 'Mozilla/5.0 (iPhone) ' + 'x' * 300})
    assert response.status_code == 302
    device, = UserTrustedDevice.query.filter_by(user_id=person.id).all()
    cookie = client.get_cookie('trusted_device', domain=DOMAIN)
    assert cookie is not None and cookie.value == device.token and cookie.http_only
    assert len(device.user_agent) == 150 and device.device_type() == 'phone'
    assert device.expires_at > utcnow() + timedelta(days=2999)

    # The next login must skip the code. The test's single app context would keep flask_login's cached user from the
    # request above, and the login page would take the new client as already signed in.
    g.pop('_login_user', None)
    fresh = app.test_client()
    fresh.set_cookie('trusted_device', device.token, domain=DOMAIN)
    again = password_login(fresh)
    assert '/auth/login/totp' not in again.headers['Location']
    assert session_user(fresh)[0] == str(db.session.get(User, person.id).id)
