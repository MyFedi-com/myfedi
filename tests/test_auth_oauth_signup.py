"""Signing up and in through an OAuth provider: app/auth/oauth_util.py, and the Mastodon callback in app/auth/routes.py,
which has to ask for an email address because Mastodon gives none.

The callback tests replace `get_token_and_user_info`, which exchanges the code for a token and reads the account.
"""
from unittest.mock import MagicMock, patch

import pytest

from app import db
from app.auth.oauth_util import (can_user_register, current_user_is_banned,
                                 current_user_is_deleted, find_new_username,
                                 get_token_and_user_info, initialize_new_user,
                                 is_country_blocked, refuse_banned_visitor)
from app.models import Instance, Site, User, UserRegistration
from tests.factories import make_community, make_local_feed, make_user, make_instance

pytestmark = pytest.mark.usefixtures('site', 'oauth_providers_configured')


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
    """An anonymous client, and a local member `Person` (capitalised on purpose). User id 1 goes to a founder first."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    site.registration_mode = 'Open'
    site.application_question = ''
    db.session.commit()
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1
    person = make_user(local, 'Person', local=True)
    person.email = 'person@example.com'
    db.session.commit()
    return app.test_client(), person


def oauth_says(**user_info):
    """Make the provider answer with this profile. `get_token_and_user_info` holds every network call the three
    providers make.
    """
    info = {'id': 'remote-1', 'email': 'someone@example.com',
            'username': 'Someone'}
    info.update(user_info)
    return patch('app.auth.oauth_util.get_token_and_user_info',
                 return_value=('a-token', info))


def no_setup():
    """Skip `finalize_user_setup`, which generates keys. Use it in every test that registers somebody."""
    return patch('app.auth.oauth_util.finalize_user_setup')


def test_the_email_local_part_becomes_the_user_name(app, env):
    client, person = env

    assert find_new_username('newcomer@example.com') == 'newcomer'


def test_a_reserved_user_name_cannot_be_taken_through_oauth(app, env):
    """The registration form reserves `admin`, and OAuth must not be a way around that."""
    client, person = env

    assert find_new_username('admin@evil.example') != 'admin'


def test_characters_outside_the_charset_are_dropped(app, env):
    """A local user name goes into an actor URL, a webfinger answer and a feed regex, so only letters, digits and
    underscores are allowed.
    """
    client, person = env

    assert find_new_username('we.ird+chars!@evil.example') == 'weirdchars'


def test_a_name_too_short_to_register_is_replaced(app, env):
    """The registration form asks for at least three characters. A local part left shorter gets a random name."""
    client, person = env

    name = find_new_username('a.b@example.com')

    assert len(name) == 10
    assert name != 'ab'


def test_a_blocked_word_in_the_local_part_is_replaced(app, env):
    """The registration form refuses such a name. Here there is nobody to tell, so the account gets a random one."""
    client, person = env

    with patch('app.auth.oauth_util.actor_contains_blocked_words',
               return_value=True):
        name = find_new_username('spamword@example.com')

    assert name != 'spamword'
    assert len(name) == 10


def test_a_name_already_held_in_another_case_is_not_reused(app, env):
    """`find_user` ignores case, so `person` beside `Person` would make a login ambiguous."""
    client, person = env

    name = find_new_username('person@other.example')

    assert name.lower() != 'person'
    assert name.startswith('person')


def test_a_community_name_is_not_available_either(app, env):
    client, person = env
    make_community('general')
    db.session.commit()

    assert find_new_username('general@example.com') != 'general'


def test_a_feed_name_is_not_available_either(app, env):
    client, person = env
    make_local_feed('newsfeed')
    db.session.commit()

    assert find_new_username('newsfeed@example.com') != 'newsfeed'


def test_a_remote_account_of_the_same_name_does_not_block_it(app, env):
    """Only names held by local accounts are taken."""
    client, person = env
    make_user(make_instance('remote.example'), 'remoteperson')
    db.session.commit()

    assert find_new_username('remoteperson@example.com') == 'remoteperson'


def test_a_name_that_stays_taken_falls_back_to_a_random_one(app, env):
    """The number of attempts is limited, so the loop cannot run forever when every candidate is taken."""
    client, person = env

    with patch('app.auth.oauth_util.user_name_is_taken', side_effect=lambda name, _domain: name.startswith('newcomer')):
        name = find_new_username('newcomer@example.com')

    assert len(name) == 10
    assert not name.startswith('newcomer')


def test_a_random_name_is_checked_too(app, env):
    with patch('app.auth.oauth_util.gibberish', side_effect=['person', 'freshname1']), \
            patch('app.auth.oauth_util.randint', return_value=1), \
            patch('app.auth.oauth_util.user_name_is_taken', side_effect=lambda name, _domain: name != 'freshname1'):
        assert find_new_username('newcomer@example.com') == 'freshname1'


def test_no_free_name_at_all_is_an_error_not_a_taken_name(app, env):
    with patch('app.auth.oauth_util.user_name_is_taken', return_value=True), pytest.raises(RuntimeError):
        find_new_username('newcomer@example.com')


def test_no_country_is_not_a_blocked_country(app, env):
    client, person = env

    assert is_country_blocked('') is False


def test_a_declined_country_is_blocked(app, env):
    client, person = env

    with patch('app.auth.oauth_util.get_setting', return_value='xx\nyy'):
        assert is_country_blocked('XX') is True


def test_a_country_that_is_not_on_the_list_is_allowed(app, env):
    client, person = env

    with patch('app.auth.oauth_util.get_setting', return_value='xx\nyy'):
        assert is_country_blocked('ZZ') is False


def test_an_unconfigured_provider_yields_nothing(app, env):
    """The caller shows one general failure for this."""
    client, person = env

    with patch('app.auth.oauth_util.oauth', MagicMock(spec=[])):
        assert get_token_and_user_info('nosuch', 'endpoint') == (None, None)


def test_the_token_and_the_profile_come_back_together(app, env):
    client, person = env
    provider = MagicMock()
    provider.authorize_access_token.return_value = 'a-token'
    provider.get.return_value.json.return_value = {'id': 'remote-1'}

    with patch('app.auth.oauth_util.oauth', MagicMock(google=provider)):
        token, user_info = get_token_and_user_info('google', 'endpoint')

    assert token == 'a-token'
    assert user_info == {'id': 'remote-1'}


def test_a_provider_that_raises_yields_nothing(app, env):
    """The exception may hold a secret, so the caller learns only that it failed."""
    client, person = env
    provider = MagicMock()
    provider.authorize_access_token.side_effect = Exception('token secret=abc')

    with patch('app.auth.oauth_util.oauth', MagicMock(google=provider)):
        assert get_token_and_user_info('google', 'endpoint') == (None, None)


def test_nobody_logged_in_is_neither_banned_nor_deleted(app, env):
    client, person = env

    with app.test_request_context('/'):
        assert current_user_is_banned() is False
        assert current_user_is_deleted() is False


def test_a_banned_account_is_banned(app, env):
    client, person = env
    person.banned = True
    db.session.commit()

    with app.test_request_context('/'):
        with patch('app.auth.oauth_util.current_user', person):
            assert current_user_is_banned() is True


def test_a_banned_ip_bans_the_account_on_it(app, env):
    client, person = env

    with app.test_request_context('/'):
        with patch('app.auth.oauth_util.current_user', person):
            with patch('app.auth.oauth_util.user_ip_banned', return_value=True):
                assert current_user_is_banned() is True


def test_a_deleted_account_is_deleted(app, env):
    client, person = env
    person.deleted = True
    db.session.commit()

    with app.test_request_context('/'):
        with patch('app.auth.oauth_util.current_user', person):
            assert current_user_is_deleted() is True


def test_an_open_instance_lets_anybody_register(app, env):
    client, person = env

    with app.test_request_context('/'):
        from flask import g
        g.site = db.session.get(Site, 1)
        assert can_user_register() is True


def test_a_closed_instance_sends_them_to_the_login_page(app, env):
    client, person = env
    db.session.get(Site, 1).registration_mode = 'Closed'
    db.session.commit()

    with app.test_request_context('/'):
        from flask import g
        g.site = db.session.get(Site, 1)
        with patch('app.auth.oauth_util.flash') as flashed:
            response = can_user_register()

    assert response.headers['Location'] == '/auth/login'
    assert 'closed' in str(flashed.call_args.args[0])


def test_applications_with_no_question_are_closed_too(app, env):
    """Nobody can answer an application with no question, so the mode counts as closed."""
    client, person = env
    site = db.session.get(Site, 1)
    site.registration_mode = 'RequireApplication'
    site.application_question = ''
    db.session.commit()

    with app.test_request_context('/'):
        from flask import g
        g.site = db.session.get(Site, 1)
        with patch('app.auth.oauth_util.flash'):
            response = can_user_register()

    assert response.headers['Location'] == '/auth/login'


def test_an_ordinary_visitor_is_not_refused(app, env):
    client, person = env

    with app.test_request_context('/'):
        assert refuse_banned_visitor() is None


def test_a_banned_ip_may_not_register(app, env):
    """A visitor with no account has no `banned` flag to check. Without this refusal they would get an account and be
    logged in to it.
    """
    client, person = env

    with app.test_request_context('/'):
        with patch('app.auth.oauth_util.user_ip_banned', return_value=True):
            with patch('app.auth.oauth_util.flash') as flashed:
                response = refuse_banned_visitor()

    assert response.headers['Location'] == '/auth/login'
    assert 'banned' in str(flashed.call_args.args[0])


def test_a_banned_cookie_may_not_register_either(app, env):
    client, person = env

    with app.test_request_context('/'):
        with patch('app.auth.oauth_util.user_cookie_banned', return_value=True):
            with patch('app.auth.oauth_util.flash'):
                response = refuse_banned_visitor()

    assert response.headers['Location'] == '/auth/login'


def test_a_banned_visitor_gets_no_account_from_the_provider(app, env):
    """The same refusal through the whole route."""
    client, person = env
    before = User.query.count()

    with oauth_says(email='brand-new@example.com'):
        with no_setup():
            with patch('app.auth.oauth_util.user_ip_banned', return_value=True):
                response = client.get('/auth/google_authorize')

    assert response.headers['Location'] == '/auth/login'
    assert User.query.count() == before


def test_a_brand_new_account_is_registered_and_sent_to_onboarding(app, env):
    client, person = env

    with oauth_says(email='brand-new@example.com'):
        with no_setup():
            response = client.get('/auth/google_authorize')

    assert response.status_code == 302
    assert response.headers['Location'] == '/auth/filter_selection'
    made = User.query.filter_by(email='brand-new@example.com').first()
    assert made is not None
    assert made.google_oauth_id == 'remote-1'


def test_a_provider_that_gives_us_no_email_is_refused(app, env):
    """A provider may leave the email out, and an account cannot be made without one."""
    client, person = env

    with oauth_says(email=None):
        with no_setup():
            with patch('app.auth.oauth_util.flash') as flashed:
                response = client.get('/auth/google_authorize')

    assert response.headers['Location'] == '/auth/login'
    assert 'email address' in str(flashed.call_args.args[0])
    assert User.query.filter_by(google_oauth_id='remote-1').first() is None


def test_an_email_that_is_already_somebodys_is_refused(app, env):
    client, person = env

    with oauth_says(email='person@example.com'):
        with no_setup():
            with patch('app.auth.oauth_util.flash') as flashed:
                response = client.get('/auth/google_authorize')

    assert response.headers['Location'] == '/auth/login'
    assert str(flashed.call_args.args[0]) == 'This email address cannot be registered at this time.'


def test_a_failed_handshake_says_nothing_about_why(app, env):
    client, person = env

    with patch('app.auth.oauth_util.get_token_and_user_info',
               return_value=(None, None)):
        with patch('app.auth.oauth_util.flash') as flashed:
            response = client.get('/auth/google_authorize')

    assert response.headers['Location'] == '/auth/login'
    assert 'OAuth server' in str(flashed.call_args.args[0])


def test_a_closed_instance_refuses_the_callback_too(app, env):
    client, person = env
    db.session.get(Site, 1).registration_mode = 'Closed'
    db.session.commit()

    with oauth_says(email='brand-new@example.com'):
        with patch('app.auth.oauth_util.flash'):
            response = client.get('/auth/google_authorize')

    assert response.headers['Location'] == '/auth/login'
    assert User.query.filter_by(email='brand-new@example.com').first() is None


def test_a_declined_country_stops_the_callback(app, env):
    client, person = env

    with oauth_says(email='brand-new@example.com'):
        with patch('app.auth.oauth_util.is_country_blocked', return_value=True):
            with patch('app.auth.oauth_util.flash'):
                response = client.get('/auth/google_authorize')

    assert response.status_code == 200
    assert b'not accepting registrations from your country' in response.data


def test_an_account_that_already_has_this_provider_id_is_logged_in(app, env):
    """The login also records when the person was last seen."""
    client, person = env
    person.google_oauth_id = 'remote-1'
    person.finished_onboarding = True
    person.last_seen = None
    db.session.commit()

    with oauth_says():
        response = client.get('/auth/google_authorize')

    assert response.headers['Location'] == '/home'
    assert person.last_seen is not None


def test_a_banned_account_is_refused_at_the_callback(app, env):
    client, person = env
    person.google_oauth_id = 'remote-1'
    person.banned = True
    db.session.commit()

    with oauth_says():
        with patch('app.auth.util.flash') as flashed:
            response = client.get('/auth/google_authorize')

    assert response.headers['Location'] == '/auth/login'
    assert 'banned' in str(flashed.call_args.args[0])


def test_the_founder_is_not_locked_out_by_an_ip_ban(app, env):
    """User id 1 set the site up and always keeps a way back in."""
    client, person = env
    founder = db.session.get(User, 1)
    founder.google_oauth_id = 'remote-1'
    founder.finished_onboarding = True
    db.session.commit()

    with oauth_says():
        with patch('app.auth.oauth_util.user_ip_banned', return_value=True):
            response = client.get('/auth/google_authorize')

    assert response.headers['Location'] == '/home'


def test_a_deleted_account_is_refused_at_the_callback(app, env):
    client, person = env
    person.google_oauth_id = 'remote-1'
    person.deleted = True
    db.session.commit()

    with oauth_says():
        with patch('app.auth.oauth_util.flash') as flashed:
            response = client.get('/auth/google_authorize')

    assert response.headers['Location'] == '/auth/login'
    assert 'deleted' in str(flashed.call_args.args[0])


def test_an_application_instance_sends_a_new_account_to_the_queue(app, env):
    """The account exists but waits for approval, and the task that checks applications is queued for it."""
    client, person = env
    site = db.session.get(Site, 1)
    site.registration_mode = 'RequireApplication'
    site.application_question = 'Why do you want to join?'
    db.session.commit()

    with oauth_says(email='brand-new@example.com'):
        with no_setup():
            with patch('app.auth.oauth_util.task_selector') as task:
                response = client.get('/auth/google_authorize')

    assert response.headers['Location'] == '/auth/please_wait'
    made = User.query.filter_by(email='brand-new@example.com').first()
    assert UserRegistration.query.filter_by(user_id=made.id).first() is not None
    assert task.call_args.args[0] == 'check_application'


def test_a_provider_that_gives_no_display_name_gets_the_user_name(app, env):
    """Falling back to the user name avoids a blank byline."""
    client, person = env

    with app.test_request_context('/'):
        from flask import g
        g.site = db.session.get(Site, 1)
        with no_setup():
            user = initialize_new_user('newcomer@example.com', '  ',
                                       'google_oauth_id', {'id': 'remote-2'},
                                       '127.0.0.1', 'GB')

    assert user.title == user.user_name == 'newcomer'


def test_content_warning_instances_start_people_seeing_everything(app, env):
    """With CONTENT_WARNING the site warns rather than hides, so a new account does not start with NSFW filtered out."""
    client, person = env

    with app.test_request_context('/'):
        from flask import g
        g.site = db.session.get(Site, 1)
        with no_setup():
            with patch.dict(app.config, {'CONTENT_WARNING': True}):
                user = initialize_new_user('newcomer@example.com', 'New',
                                           'google_oauth_id',
                                           {'id': 'remote-2'},
                                           '127.0.0.1', 'GB')

    assert user.hide_nsfw == 0


def test_the_mastodon_form_is_shown_once_the_provider_answers(app, env):
    """Mastodon gives no email, so the callback shows a form for one and keeps the profile in the session."""
    client, person = env

    with oauth_says(email=None, id='remote-9'):
        response = client.get('/auth/mastodon_authorize')

    assert response.status_code == 200
    with client.session_transaction() as session:
        assert session['user_info']['id'] == 'remote-9'


def test_an_email_somebody_else_holds_is_refused_on_the_form(app, env):
    """Login by email, the reset request and the resend form all expect one account per address."""
    client, person = env
    with client.session_transaction() as session:
        session['user_info'] = {'id': 'remote-9', 'username': 'Someone'}

    with no_setup():
        with patch('app.auth.forms.captcha_enabled', return_value=False):
            response = client.post('/auth/mastodon_authorize',
                                   data={'email': 'person@example.com',
                                         'submit': 'Register'})

    assert response.status_code == 200
    assert b'This email address cannot be registered at this time.' in response.data
    assert User.query.filter_by(email='person@example.com').count() == 1


def test_the_mastodon_form_registers_an_account_with_a_free_email(app, env):
    """The refusal above must not stop an ordinary sign-up."""
    client, person = env
    with client.session_transaction() as session:
        session['user_info'] = {'id': 'remote-9', 'username': 'Someone'}

    with no_setup():
        response = client.post('/auth/mastodon_authorize',
                               data={'email': 'brand-new@example.com',
                                     'submit': 'Register'})

    assert response.status_code == 302
    made = User.query.filter_by(email='brand-new@example.com').first()
    assert made is not None
    assert made.mastodon_oauth_id == 'remote-9'


def test_a_banned_visitor_gets_no_account_from_the_mastodon_form(app, env):
    """The same refusal as for the callback, on the form."""
    client, person = env
    with client.session_transaction() as session:
        session['user_info'] = {'id': 'remote-9', 'username': 'Someone'}
    before = User.query.count()

    with no_setup():
        with patch('app.auth.oauth_util.user_ip_banned', return_value=True):
            with patch('app.auth.oauth_util.flash'):
                response = client.post('/auth/mastodon_authorize',
                                       data={'email': 'brand-new@example.com',
                                             'submit': 'Register'})

    assert response.headers['Location'] == '/auth/login'
    assert User.query.count() == before


def test_a_refused_email_can_be_corrected(app, env):
    """The provider's token is already spent. If the profile left the session with the refusal, a second attempt would
    ask the provider again and fail.
    """
    client, person = env
    with client.session_transaction() as session:
        session['user_info'] = {'id': 'remote-9', 'username': 'Someone'}

    with no_setup():
        client.post('/auth/mastodon_authorize',
                    data={'email': 'person@example.com', 'submit': 'Register'})
        response = client.post('/auth/mastodon_authorize',
                               data={'email': 'brand-new@example.com',
                                     'submit': 'Register'})

    assert response.status_code == 302
    assert User.query.filter_by(email='brand-new@example.com').first() is not None


def test_a_form_that_does_not_validate_is_shown_again(app, env):
    """Going on to `handle_oauth_authorize` would ask the provider for a token already spent, and blame the OAuth
    server.
    """
    client, person = env
    with client.session_transaction() as session:
        session['user_info'] = {'id': 'remote-9', 'username': 'Someone'}

    response = client.post('/auth/mastodon_authorize',
                           data={'email': '', 'submit': 'Register'})

    assert response.status_code == 200
    assert b'problem with the OAuth server' not in response.data
