"""The login form, the password-reset link and the email-verification link: the parts of app/auth/routes.py anyone can
reach without an account. Several tests check that an answer does not reveal whether an account exists.
"""
from unittest.mock import patch

import pytest

from app import db
from app.models import Instance, Site, User, UserRegistration
from app.utils import utcnow
from tests.factories import make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


def instance(domain='test.piefed.local', software='piefed'):
    """The instance row for `domain`, made if the `site` fixture has not made it already."""
    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


def as_user(app, user):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


@pytest.fixture
def env(app, db_session):
    """An anonymous client, and a verified local member `person` with keys and a password.

    The first user made is not `person`, because user id 1 gets special treatment as the founder.
    """
    site = db.session.get(Site, 1)
    site.private_instance = False
    site.registration_mode = 'Open'
    site.tos_url = None
    db.session.commit()
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1
    person = make_user(local, 'person', local=True, with_keys=True)
    person.email = 'person@example.com'
    person.verified = True
    person.set_password('a-good-password')
    db.session.commit()
    return app.test_client(), person


def flashes(response):
    return response.data.decode()


def login_with(client, name, password):
    return client.post('/auth/login',
                       data={'user_name': name, 'password': password,
                             'timezone': 'UTC', 'submit': 'Log In'},
                       follow_redirects=False)


def test_logging_in(app, env):
    anon, person = env

    response = login_with(anon, 'person', 'a-good-password')

    assert response.status_code == 302
    with anon.session_transaction() as session:
        assert str(session['_user_id']) == str(person.id)


def test_logging_in_by_email(app, env):
    """`find_user` accepts the address as well as the name."""
    anon, person = env

    response = login_with(anon, 'person@example.com', 'a-good-password')

    assert response.status_code == 302
    with anon.session_transaction() as session:
        assert str(session['_user_id']) == str(person.id)


def test_logging_in_by_email_ignores_its_case(app, env):
    """The web and API logins share one finder, which ignores the case of an address."""
    anon, person = env

    response = login_with(anon, 'Person@Example.COM', 'a-good-password')

    assert response.status_code == 302
    with anon.session_transaction() as session:
        assert str(session['_user_id']) == str(person.id)


@pytest.mark.parametrize('name, password', [
    ('person', 'the-wrong-password'),
    ('nobody-at-all', 'a-good-password'),
])
def test_a_failed_login_says_the_same_thing_either_way(app, env, name,
                                                       password):
    """Two different messages would tell a caller which accounts exist here."""
    anon, person = env

    with patch('app.auth.util.flash') as flashed:
        response = login_with(anon, name, password)

    assert response.status_code == 302
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'Invalid user name or password' in messages
    assert 'No account exists' not in messages
    with anon.session_transaction() as session:
        assert '_user_id' not in session


def test_the_failure_message_offers_the_reset_link(app, env):
    """It is shown for every failure, so it reveals nothing, and it also helps accounts made through OAuth, which have
    no password.
    """
    anon, person = env

    with patch('app.auth.util.flash') as flashed:
        login_with(anon, 'person', 'the-wrong-password')

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert '/auth/reset_password_request' in messages


def test_an_account_with_no_password_answers_the_same_way(app, env):
    """A special message here would reveal both that the account exists and that it has no password."""
    anon, person = env
    person.password_hash = None
    db.session.commit()

    with patch('app.auth.util.flash') as flashed:
        login_with(anon, 'person', 'anything-at-all')

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'Invalid user name or password' in messages


def test_a_deleted_account_answers_the_same_way(app, env):
    anon, person = env
    person.deleted = True
    db.session.commit()

    with patch('app.auth.util.flash') as flashed:
        response = login_with(anon, 'person', 'a-good-password')

    assert response.status_code == 302
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'Invalid user name or password' in messages
    with anon.session_transaction() as session:
        assert '_user_id' not in session


def test_a_banned_account_is_told_so(app, env):
    """A ban is no secret from the person banned, and the message stops them retrying."""
    anon, person = env
    person.banned = True
    db.session.commit()

    with patch('app.auth.util.flash') as flashed:
        response = login_with(anon, 'person', 'a-good-password')

    assert response.status_code == 302
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'You have been banned' in messages
    with anon.session_transaction() as session:
        assert '_user_id' not in session


def test_an_unverified_account_is_sent_to_check_its_email(app, env):
    anon, person = env
    person.verified = False
    db.session.commit()

    response = login_with(anon, 'person', 'a-good-password')

    assert response.headers['Location'] == '/auth/check_email'


def test_an_account_waiting_for_approval_is_told_to_wait(app, env):
    anon, person = env
    db.session.add(UserRegistration(user_id=person.id, status=0))
    db.session.commit()

    response = login_with(anon, 'person', 'a-good-password')

    assert response.headers['Location'] == '/auth/please_wait'


def test_the_login_page_renders(app, env):
    anon, person = env

    with patch('app.auth.routes.render_login_form',
               return_value='rendered') as render:
        response = anon.get('/auth/login')

    assert response.status_code == 200
    assert render.call_args is not None


def test_somebody_already_logged_in_is_sent_on(app, env):
    anon, person = env

    response = as_user(app, person).get('/auth/login')

    assert response.status_code == 302
    assert '/auth/login' not in response.headers['Location']


def test_logging_out(app, env):
    anon, person = env
    client = as_user(app, person)

    response = client.get('/auth/logout')

    assert response.status_code == 302
    with client.session_transaction() as session:
        assert '_user_id' not in session


def test_logging_out_clears_low_bandwidth_mode(app, env):
    """The cookie outlives the session, so a shared browser would otherwise keep the last person's setting."""
    anon, person = env

    response = as_user(app, person).get('/auth/logout')

    assert 'low_bandwidth=0' in response.headers['Set-Cookie']


def resend_to(client, email):
    return client.post('/auth/resend_email',
                       data={'email': email,
                             'submit': 'Resend verification email'})


@pytest.mark.parametrize('email', ['person@example.com', 'nobody@example.com'])
def test_the_resend_form_says_the_same_thing_either_way(app, env, email):
    """Two different messages would tell a caller which addresses are registered."""
    anon, person = env

    with patch('app.auth.util.send_email_verification'):
        with patch('app.auth.routes.flash') as flashed:
            response = resend_to(anon, email)

    assert response.headers['Location'] == '/auth/check_email'
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'If an account exists' in messages
    assert 'No user found' not in messages


def test_a_known_address_is_actually_sent_the_email(app, env):
    anon, person = env
    person.verified = False
    db.session.commit()

    with patch('app.auth.util.send_email_verification') as sent:
        resend_to(anon, 'person@example.com')

    assert sent.call_args.args[0].id == person.id


def test_an_unknown_address_is_sent_nothing(app, env):
    """The message is the same as for a known address, but the form cannot be used to mail strangers."""
    anon, person = env

    with patch('app.auth.util.send_email_verification') as sent:
        resend_to(anon, 'nobody@example.com')

    assert sent.call_args is None


def test_an_account_with_no_verification_token_is_given_one(app, env):
    """Without a token the link in the email could not work."""
    anon, person = env
    person.verification_token = None
    db.session.commit()

    with patch('app.auth.util.send_email_verification'):
        resend_to(anon, 'person@example.com')

    db.session.refresh(person)
    assert person.verification_token


def test_a_mail_server_that_refuses_says_so(app, env):
    anon, person = env

    with patch('app.auth.util.send_email_verification',
               side_effect=Exception('smtp is down')):
        with patch('app.auth.routes.flash') as flashed:
            response = resend_to(anon, 'person@example.com')

    assert response.headers['Location'] == '/auth/resend_email'
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'Problem sending email' in messages


def test_the_resend_form_renders(app, env):
    anon, person = env

    with patch('app.auth.routes.render_template',
               return_value='rendered') as render:
        response = anon.get('/auth/resend_email')

    assert response.status_code == 200
    assert render.call_args.args[0] == 'auth/resend_email_request.html'


def test_somebody_logged_in_has_nothing_to_resend(app, env):
    anon, person = env

    response = as_user(app, person).get('/auth/resend_email')

    assert response.status_code == 302


def reset_with(client, token, password='a-brand-new-password'):
    return client.post(f'/auth/reset_password/{token}',
                       data={'password': password, 'password2': password,
                             'submit': 'Set password'})


def test_resetting_a_password(app, env):
    anon, person = env
    token = person.get_reset_password_token()

    response = reset_with(anon, token)

    assert response.status_code == 302
    db.session.refresh(person)
    assert person.check_password('a-brand-new-password')


def test_a_reset_link_works_only_once(app, env):
    """The link outlives the reset in browser history, a forwarded message or a shared device, so using it must spend
    it. The token holds a fingerprint of the password, which the reset changes.
    """
    anon, person = env
    token = person.get_reset_password_token()
    reset_with(anon, token, 'the-first-new-password')

    response = reset_with(anon, token, 'the-second-new-password')

    db.session.refresh(person)
    assert person.check_password('the-first-new-password')
    assert not person.check_password('the-second-new-password')
    assert response.headers['Location'] == '/home'


def test_a_link_issued_before_another_reset_is_spent_too(app, env):
    """Both were issued against the password that has now changed."""
    anon, person = env
    first = person.get_reset_password_token()
    second = person.get_reset_password_token()
    reset_with(anon, first, 'the-first-new-password')

    reset_with(anon, second, 'the-second-new-password')

    db.session.refresh(person)
    assert person.check_password('the-first-new-password')


def test_a_link_is_spent_by_any_other_password_change(app, env):
    """The token is bound to the password it was issued against, wherever the change is made."""
    anon, person = env
    token = person.get_reset_password_token()
    person.set_password('changed-somewhere-else')
    db.session.commit()

    reset_with(anon, token, 'from-the-stale-link')

    db.session.refresh(person)
    assert person.check_password('changed-somewhere-else')


def test_a_token_with_no_fingerprint_is_refused(app, env):
    """A token without the `pw` claim is not bound to any password, so it could be used again and again."""
    import jwt
    from time import time
    anon, person = env
    legacy = jwt.encode({'reset_password': person.id, 'exp': time() + 600},
                        app.config['SECRET_KEY'], algorithm='HS256')

    reset_with(anon, legacy, 'from-a-legacy-link')

    db.session.refresh(person)
    assert person.check_password('a-good-password')


def test_a_token_for_an_account_that_is_gone(app, env):
    anon, person = env
    token = person.get_reset_password_token()
    person_id = person.id
    db.session.delete(person)
    db.session.commit()

    response = anon.post(f'/auth/reset_password/{token}',
                         data={'password': 'x' * 12, 'password2': 'x' * 12,
                               'submit': 'Set password'})

    assert response.status_code == 302
    assert db.session.get(User, person_id) is None


def test_a_token_that_is_not_a_token(app, env):
    anon, person = env

    response = anon.get('/auth/reset_password/not-a-real-token')

    assert response.status_code == 302
    assert response.headers['Location'] == '/home'


def test_an_expired_token(app, env):
    anon, person = env
    token = person.get_reset_password_token(expires_in=-1)

    reset_with(anon, token, 'too-late')

    db.session.refresh(person)
    assert person.check_password('a-good-password')


def test_the_reset_form_renders_for_a_good_token(app, env):
    anon, person = env
    token = person.get_reset_password_token()

    with patch('app.auth.routes.render_template',
               return_value='rendered') as render:
        response = anon.get(f'/auth/reset_password/{token}')

    assert response.status_code == 200
    # The page's template names no domain. The links in the base template follow the storefront.
    assert render.call_args.args == ('auth/reset_password.html',)
    assert 'domain' not in render.call_args.kwargs


def test_somebody_logged_in_does_not_need_a_reset_link(app, env):
    anon, person = env
    token = person.get_reset_password_token()

    response = as_user(app, person).get(f'/auth/reset_password/{token}')

    assert response.status_code == 302


def request_reset(client, email):
    return client.post('/auth/reset_password_request',
                       data={'email': email,
                             'submit': 'Request password reset'})


def test_asking_for_a_reset_link(app, env):
    anon, person = env

    with patch('app.auth.util.send_password_reset_email') as sent:
        response = request_reset(anon, 'person@example.com')

    assert response.status_code == 302
    assert sent.call_args.args[0].id == person.id


@pytest.mark.parametrize('email', ['person@example.com', 'nobody@example.com'])
def test_the_reset_request_says_the_same_thing_either_way(app, env, email):
    anon, person = env

    with patch('app.auth.util.send_password_reset_email'):
        with patch('app.auth.routes.flash') as flashed:
            request_reset(anon, email)

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'If an account exists' in messages


def test_the_reset_request_answers_byte_for_byte_the_same(app, env):
    """The status, the redirect and the flash category must match as well as the words, or the pair tells which
    addresses have accounts.
    """
    answers = []
    for email in ('person@example.com', 'nobody@example.com'):
        client = app.test_client()
        with patch('app.auth.util.send_password_reset_email'):
            response = request_reset(client, email)
        with client.session_transaction() as session:
            answers.append((response.status_code, response.headers.get('Location'), response.data,
                            session.get('_flashes')))
    assert answers[0] == answers[1]
    assert answers[0][:2] == (302, '/auth/login')


def test_an_unknown_address_is_sent_no_reset_link(app, env):
    anon, person = env

    with patch('app.auth.util.send_password_reset_email') as sent:
        request_reset(anon, 'nobody@example.com')

    assert sent.call_args is None


@pytest.mark.parametrize('email', ['postmaster@example.com',
                                   'abuse@example.com', 'noc@example.com'])
def test_role_addresses_are_refused(app, env, email):
    """A reset mailed to a role address reaches whoever reads that mailbox, not the account holder."""
    anon, person = env

    with patch('app.auth.util.send_password_reset_email') as sent:
        with patch('app.auth.routes.flash') as flashed:
            request_reset(anon, email)

    assert sent.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'cannot use that email address' in messages


def test_the_reset_request_form_renders(app, env):
    anon, person = env

    with patch('app.auth.routes.render_template',
               return_value='rendered') as render:
        response = anon.get('/auth/reset_password_request')

    assert response.status_code == 200
    assert render.call_args.args[0] == 'auth/reset_password_request.html'


def test_somebody_logged_in_does_not_need_a_reset(app, env):
    anon, person = env

    response = as_user(app, person).get('/auth/reset_password_request')

    assert response.status_code == 302


def test_verifying_an_email_address(app, env):
    anon, person = env
    person.verified = False
    person.verification_token = 'a-token'
    person.private_key = None
    db.session.commit()

    with patch('app.auth.util.finalize_user_setup') as finalized:
        response = anon.get('/auth/verify_email/a-token')

    assert response.status_code == 302
    db.session.refresh(person)
    assert person.verified is True
    assert finalized.call_args.args[0].id == person.id


def test_verifying_rotates_the_token(app, env):
    """The link works once: its token is replaced when it is used."""
    anon, person = env
    person.verified = False
    person.verification_token = 'a-token'
    db.session.commit()

    with patch('app.auth.util.finalize_user_setup'):
        anon.get('/auth/verify_email/a-token')

    db.session.refresh(person)
    assert person.verification_token != 'a-token'


def test_clicking_the_link_twice_is_harmless(app, env):
    """People double-click links in email."""
    anon, person = env
    person.verified = True
    person.verification_token = 'a-token'
    db.session.commit()

    with patch('app.auth.util.finalize_user_setup') as finalized:
        with patch('app.auth.routes.flash') as flashed:
            response = anon.get('/auth/verify_email/a-token')

    assert response.headers['Location'] == '/auth/login'
    assert finalized.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'Thank you for verifying' in messages


def test_a_banned_account_cannot_verify(app, env):
    anon, person = env
    person.verified = False
    person.banned = True
    person.verification_token = 'a-token'
    db.session.commit()

    with patch('app.auth.routes.flash') as flashed:
        response = anon.get('/auth/verify_email/a-token')

    assert response.headers['Location'] == '/home'
    db.session.refresh(person)
    assert person.verified is False
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'You have been banned' in messages


def test_a_token_nobody_holds(app, env):
    anon, person = env

    with patch('app.auth.routes.flash') as flashed:
        response = anon.get('/auth/verify_email/not-anybodys-token')

    assert response.headers['Location'] == '/home'
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'validation failed' in messages


def test_verifying_moves_an_application_into_the_queue(app, env):
    """An application has status -1 until the address is verified. Only then do admins see it and hear about it."""
    anon, person = env
    person.verified = False
    person.verification_token = 'a-token'
    db.session.commit()
    application = UserRegistration(user_id=person.id, status=-1)
    db.session.add(application)
    db.session.commit()

    with patch('app.auth.util.notify_admins_of_registration') as notified:
        response = anon.get('/auth/verify_email/a-token')

    db.session.refresh(application)
    assert application.status == 0
    assert notified.call_args.args[0].id == application.id
    assert response.headers['Location'] == '/auth/please_wait'


def test_an_application_already_in_the_queue_is_not_announced_again(app, env):
    """Only an application with status -1 is moved. One already in the queue must not be announced twice, whether by a
    second click or a changed address.
    """
    anon, person = env
    person.verified = False
    person.verification_token = 'a-token'
    db.session.commit()
    application = UserRegistration(user_id=person.id, status=0)
    db.session.add(application)
    db.session.commit()

    with patch('app.auth.util.notify_admins_of_registration') as notified:
        anon.get('/auth/verify_email/a-token')

    assert notified.call_args is None
    db.session.refresh(application)
    assert application.status == 0


def test_an_account_that_already_has_keys_is_not_set_up_again(app, env):
    """Changing an email address runs this same path. Setting the account up again would replace its keys, and it would
    stop federating.
    """
    anon, person = env
    person.verified = False
    person.verification_token = 'a-token'
    db.session.commit()
    assert person.private_key is not None

    with patch('app.auth.util.finalize_user_setup') as finalized:
        anon.get('/auth/verify_email/a-token')

    assert finalized.call_args is None


def test_verifying_logs_the_person_in(app, env):
    anon, person = env
    person.verified = False
    person.verification_token = 'a-token'
    db.session.commit()

    with patch('app.auth.util.finalize_user_setup'):
        anon.get('/auth/verify_email/a-token')

    with anon.session_transaction() as session:
        assert str(session['_user_id']) == str(person.id)


def test_a_verified_applicant_is_told_when_approval_is_needed(app, env):
    anon, person = env
    site = db.session.get(Site, 1)
    site.registration_mode = 'RequireApplication'
    person.verified = False
    person.verification_token = 'a-token'
    db.session.commit()

    with patch('app.auth.routes.send_registration_approved_email') as sent:
        with patch('app.auth.util.finalize_user_setup'):
            anon.get('/auth/verify_email/a-token')

    assert sent.call_args.args[0].id == person.id


def test_an_empty_token_is_not_a_token(app, env):
    anon, person = env

    assert anon.get('/auth/verify_email/').status_code in (301, 308, 404)


@pytest.mark.parametrize('path, marker', [
    ('/auth/please_wait', b'Account under review'),
    ('/auth/check_email', b'Check your email'),
    ('/auth/not_trustworthy', b'low reputation'),
])
def test_the_waiting_rooms_render(app, env, path, marker):
    anon, person = env

    response = anon.get(path)

    assert response.status_code == 200
    assert marker in response.data


def test_the_validation_required_page(app, env):
    anon, person = env

    response = anon.get('/auth/validation_required')

    assert response.status_code == 200


def test_the_permission_denied_page(app, env):
    anon, person = env

    response = anon.get('/auth/permission_denied')

    assert response.status_code == 200
