"""Signing up with an address that already has an account. Where the site checks addresses by email and charges no
fee, the answer is the same as for any other sign-up, and the address's holder is told by email. Elsewhere the form
refuses the address.
"""
from unittest.mock import patch

import pytest

from app import db
from app.auth.util import find_user, register_user_from_api
from app.email import send_address_taken_email, send_verification_email
from app.models import Instance, Site, User, UserRegistration
from app.shared.tasks.users import check_user_application
from app.utils import set_setting
from tests.factories import make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')

PASSWORD = 'a-good-password'   # noqa: S105 - a made-up test account's
TAKEN, FREE = 'Holder@example.com', 'free@example.com'
TOLD = 'This email address cannot be registered at this time.'


@pytest.fixture
def world(app, db_session, monkeypatch):
    """A site that verifies addresses, with one account holding the taken address. Mail and the directory (LDAP) are
    mocks.
    """
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    site = db.session.get(Site, 1)
    site.registration_mode, site.private_instance, site.tos_url = 'Open', False, None
    set_setting('captcha_enabled', False)
    set_setting('email_verification', True)
    local = Instance.query.filter_by(domain='test.piefed.local').first() or \
        make_instance('test.piefed.local', software='piefed')
    make_user(local, 'founder', local=True)
    holder = make_user(local, 'holder', local=True)
    holder.email, holder.verified = 'holder@example.com', True
    db.session.commit()
    with patch('app.email.send_async_email') as mail, patch('app.auth.util.sync_user_to_ldap') as ldap, \
            patch('app.auth.util.handle_abandoned_open_instance'), patch('app.auth.routes.handle_abandoned_open_instance'):
        yield {'app': app, 'holder': holder, 'mail': mail.delay, 'ldap': ldap, 'site': site}


def sign_up(world, email, name, **more):
    """The answer to the web form, all a visitor gets of it."""
    client = world['app'].test_client()
    response = client.post('/auth/register', data={
        'user_name': name, 'hp_field': '', 'real_email': email, 'password': PASSWORD, 'password2': PASSWORD,
        'timezone': 'UTC', 'submit': 'Register', **more})
    with client.session_transaction() as session:
        return response.status_code, response.headers.get('Location'), session.get('_flashes')


def refused(world, email, name) -> dict:
    """The form's errors, where the web form is shown again."""
    with patch('app.auth.routes.render_registration_form', return_value='the form') as shown:
        assert sign_up(world, email, name)[0] == 200
    return shown.call_args.args[0].errors


def named(name):
    return User.query.filter_by(user_name=name).one_or_none()


def recipients(world):
    return [call.args[2] for call in world['mail'].call_args_list]


def test_the_web_answers_a_taken_address_as_a_free_one(world):
    assert sign_up(world, TAKEN, 'first') == sign_up(world, FREE, 'second') == (302, '/auth/check_email', None)
    assert recipients(world) == [['holder@example.com'], [FREE]]
    subject, _sender, _to, body = world['mail'].call_args_list[0].args[:4]
    assert 'You already have an account' in subject
    assert 'holder' in body and '/auth/login' in body and '/auth/reset_password_request' in body
    assert 'first' not in body   # a stranger chose that name
    world['ldap'].assert_not_called()   # the directory would tell them apart


def test_the_account_made_has_no_address_and_is_not_verified(world):
    sign_up(world, TAKEN, 'first')
    made = named('first')
    assert made.email is None and made.verified is False and made.email_domain() == ''
    assert User.query.filter(db.func.lower(User.email) == TAKEN.lower()).all() == [world['holder']]


def test_neither_the_name_nor_the_password_tells_afterwards(world):
    """Trying the name again, or logging in with it, answers alike after either sign-up."""
    sign_up(world, TAKEN, 'first')
    sign_up(world, FREE, 'second')
    answers = []
    for name in ('first', 'second'):
        client = world['app'].test_client()
        login = client.post('/auth/login', data={'user_name': name, 'password': PASSWORD})
        answers.append((refused(world, 'other@example.com', name), login.status_code, login.headers['Location']))
    assert answers[0] == answers[1] == \
        ({'user_name': ['An account with this user name already exists.']}, 302, '/auth/check_email')


@pytest.fixture
def signed_up(world):
    """Both sign-ups made: one with the taken address, one with a free one. The holder's own password is different."""
    world['holder'].set_password('the-holders-own')
    db.session.commit()
    sign_up(world, TAKEN, 'first')
    sign_up(world, FREE, 'second')
    return world


def test_logging_in_with_the_address_does_not_tell_on_the_web(signed_up):
    answers = []
    for email in (TAKEN, FREE):
        client = signed_up['app'].test_client()
        response = client.post('/auth/login', data={'user_name': email, 'password': PASSWORD})
        with client.session_transaction() as session:
            answers.append((response.status_code, response.headers['Location'], session.get('_flashes')))
    assert answers[0] == answers[1]
    assert answers[0][1] == '/auth/login' and 'Invalid user name or password' in str(answers[0][2])


def test_logging_in_with_the_address_does_not_tell_in_the_api(signed_up):
    answers = [signed_up['app'].test_client().post('/api/alpha/user/login', json={'username': email, 'password': PASSWORD})
               for email in (TAKEN, FREE)]
    assert [(a.status_code, a.get_json()['message']) for a in answers] == [(400, 'incorrect_login')] * 2


def test_logging_in_with_the_address_does_not_tell_over_nntp(signed_up):
    from app.nntp.server import NNTPAuthenticationError, _authenticate
    said = []
    for email in (TAKEN, FREE):
        with pytest.raises(NNTPAuthenticationError) as refused:
            _authenticate(email, PASSWORD)
        said.append(str(refused.value))
    assert said == ['Invalid username or password'] * 2


@pytest.mark.parametrize('change', ['verified', 'waiting to pay', 'no check'])
def test_the_address_still_names_an_account_it_may(signed_up, change):
    from app.utils import utcnow
    made = named('second')
    with signed_up['app'].test_request_context('/', base_url='https://test.piefed.local'):
        assert find_user(FREE) is None and find_user('second') == made
        if change == 'verified':
            made.verified = True
        elif change == 'waiting to pay':
            made.registration_pending_since = utcnow()
        else:
            set_setting('email_verification', False)
        db.session.commit()
        assert find_user(FREE) == made


def test_the_directory_is_written_when_the_verified_account_logs_in(signed_up):
    made = named('second')
    made.verified, made.private_key = True, 'x'
    db.session.commit()
    signed_up['app'].test_client().post('/auth/login', data={'user_name': FREE, 'password': PASSWORD})
    signed_up['ldap'].assert_called_once_with('second', FREE, PASSWORD)


def test_an_api_login_by_name_writes_neither_to_the_directory(signed_up):
    answers = []
    with patch('app.shared.auth.sync_user_to_ldap') as ldap:
        for name in ('first', 'second'):
            response = signed_up['app'].test_client().post('/api/alpha/user/login',
                                                           json={'username': name, 'password': PASSWORD})
            answers.append((response.status_code, response.get_json()['message']))
        ldap.assert_not_called()
        made = named('second')
        made.verified = True
        db.session.commit()
        signed_up['app'].test_client().post('/api/alpha/user/login', json={'username': 'second', 'password': PASSWORD})
        ldap.assert_called_once_with('second', FREE, PASSWORD)
    assert answers == [(400, 'email_not_verified')] * 2


def test_the_api_answers_a_taken_address_as_a_free_one(world):
    answers = []
    for email, name in ((TAKEN, 'first'), (FREE, 'second')):
        response = world['app'].test_client().post('/api/alpha/user/register', json={
            'username': name, 'email': email, 'password': PASSWORD, 'password_verify': PASSWORD})
        answers.append((response.status_code, response.get_json()))
    assert answers[0] == answers[1] == (200, {'jwt': None, 'registration_created': False, 'verify_email_sent': True})
    assert recipients(world) == [['holder@example.com'], [FREE]]
    world['ldap'].assert_not_called()


def test_an_application_waits_for_the_check_like_any_other(world):
    world['site'].registration_mode, world['site'].application_question = 'RequireApplication', 'Why?'
    db.session.commit()
    assert sign_up(world, TAKEN, 'first', question='Because') == sign_up(world, FREE, 'second', question='Because')
    assert [UserRegistration.query.filter_by(user_id=named(name).id).one().status for name in ('first', 'second')] == \
        [-1, -1]


def test_other_sites_are_not_asked_about_an_account_without_an_address(world):
    set_setting('ban_check_servers', 'other.example')
    made = make_user(world['holder'].instance, 'first', local=True)
    made.email, made.ip_address = None, ''
    db.session.flush()
    application = UserRegistration(user_id=made.id, answer='x', status=-1)
    db.session.add(application)
    db.session.commit()
    with patch('app.shared.tasks.users._capped_request') as asked:
        check_user_application(application.id)
    asked.assert_not_called()


def test_the_form_says_so_where_addresses_are_not_checked(world):
    set_setting('email_verification', False)
    assert refused(world, TAKEN, 'first') == {'real_email': [TOLD]}
    assert named('first') is None
    world['mail'].assert_not_called()


def test_the_form_says_so_on_a_paid_domain(app, world):
    from app.auth.forms import tells_taken_address
    with app.test_request_context('/auth/register'):
        assert tells_taken_address() is False
        with patch('app.auth.forms.paid_registration', return_value=True):
            assert tells_taken_address() is True


def test_somebody_who_has_shown_the_address_is_theirs_is_told(app, world):
    from flask import g
    with app.test_request_context('/', base_url='https://test.piefed.local'):
        g.site = world['site']
        with pytest.raises(Exception, match=f'real_email: {TOLD}'):
            register_user_from_api({'username': 'first', 'email': TAKEN, 'password': PASSWORD,
                                    'password_verify': PASSWORD}, address_checked=True, captcha_checked=True)
    assert named('first') is None


def test_a_deleted_holder_is_not_told_to_log_in(app, world):
    world['holder'].deleted = True
    db.session.commit()
    with app.test_request_context('/', base_url='https://test.piefed.local'):
        send_address_taken_email(world['holder'])
    text, html = world['mail'].call_args.args[3:5]
    for body in (text, html):
        assert 'has been deleted' in body and '/auth/login' not in body


def test_no_check_is_mailed_to_an_account_without_an_address(world):
    world['holder'].email = None
    send_verification_email(world['holder'])
    world['mail'].assert_not_called()
