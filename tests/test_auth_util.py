"""app/auth/util.py: where a visitor is from, who is told about an application, the steps of a registration, and where a
login lands. A few tests at the end cover the routes that use it.
"""
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app import cache, db
from app.auth.util import (configure_bandwidth_cookies, create_new_user_from_ldap,
                           create_registration_application, get_country,
                           get_font_preference, handle_user_application,
                           ip2location, no_admins_logged_in_recently,
                           normalize_username, notify_admins_of_registration,
                           random_token, render_registration_form,
                           send_email_verification)
from app.models import (Instance, Notification, Role, RolePermission, Site, User,
                        UserRegistration, role_grant)
from tests.factories import grant_role, make_community, make_community_member, make_instance, make_user, staff_role

pytestmark = pytest.mark.usefixtures('site')


def instance(domain='test.piefed.local', software='piefed'):
    """The instance row for `domain`, made if the `site` fixture has not made it already."""
    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


@pytest.fixture
def env(app, db_session):
    """An anonymous client, and the founder, who is user id 1."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    site.registration_mode = 'Open'
    site.application_question = ''
    site.tos_url = None
    db.session.commit()
    local = instance()
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1
    db.session.commit()
    cache.delete('ip_1.2.3.4')
    return app.test_client(), founder


def with_token(app, **overrides):
    """Configure an ipinfo token, without which nothing is looked up, and no country header."""
    config = {'IPINFO_TOKEN': 'a-token', 'COUNTRY_SOURCE_HEADER': ''}
    config.update(overrides)
    return patch.dict(app.config, config)


def answering(payload, status_code=200):
    """Make the lookup service answer with `payload`."""
    response = MagicMock(status_code=status_code)
    response.json.return_value = payload
    return patch('app.auth.util.get_request', return_value=response)


def give_role(user, role_id, name):
    """Give the user the role with this id, making the role if it is not there."""
    role = db.session.get(Role, role_id) or Role(id=role_id, name=name, built_in=name == 'Admin')
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id,
                                                 role_id=role.id))
    db.session.commit()
    return role


def test_no_address_is_no_location(app, env):
    client, founder = env

    assert ip2location(None) == {}
    assert ip2location('') == {}


def test_an_instance_with_no_token_looks_nothing_up(app, env):
    """The service is optional."""
    client, founder = env

    with patch.dict(app.config, {'IPINFO_TOKEN': ''}):
        with patch('app.auth.util.get_request') as asked:
            assert ip2location('1.2.3.4') == {}

    asked.assert_not_called()


def test_a_location_comes_back_whole(app, env):
    client, founder = env

    with with_token(app):
        with answering({'city': 'Leeds', 'region': 'England', 'country': 'GB',
                        'postal': 'LS1', 'timezone': 'Europe/London'}):
            assert ip2location('1.2.3.4') == {
                'city': 'Leeds', 'region': 'England', 'country': 'GB',
                'postal': 'LS1', 'timezone': 'Europe/London'}


def test_an_answer_with_no_postcode_is_still_an_answer(app, env):
    client, founder = env

    with with_token(app):
        with answering({'city': 'Leeds', 'region': 'England', 'country': 'GB',
                        'timezone': 'Europe/London'}):
            assert ip2location('1.2.3.4')['postal'] == ''


def test_localhost_is_looked_up_as_a_real_address(app, env):
    """The service knows nothing about 127.0.0.1, so a developer gets the answer for a public address instead."""
    client, founder = env

    with with_token(app):
        with answering({'city': 'Leeds', 'region': 'England',
                        'country': 'GB', 'timezone': 'Europe/London'}) as asked:
            ip2location('127.0.0.1')

    assert '208.97.120.117' in asked.call_args.args[0]


def test_a_lookup_service_that_is_down_is_not_a_failed_login(app, env):
    """The country is looked up at every registration, login and OAuth callback, so an outage of the service must not
    stop them.
    """
    client, founder = env

    with with_token(app):
        with patch('app.auth.util.get_request',
                   side_effect=httpx.HTTPError('boom')):
            assert ip2location('1.2.3.4') == {}


def test_a_body_that_is_not_json_is_not_a_failed_login_either(app, env):
    client, founder = env
    response = MagicMock(status_code=200)
    response.json.side_effect = ValueError('not json')

    with with_token(app):
        with patch('app.auth.util.get_request', return_value=response):
            assert ip2location('1.2.3.4') == {}


def test_a_refusal_from_the_service_is_no_location(app, env):
    client, founder = env

    with with_token(app):
        with answering({}, status_code=429):
            assert ip2location('1.2.3.4') == {}


def test_a_private_address_has_no_location(app, env):
    """For a private or reserved address ipinfo answers with `bogon` and no city, region or country. Every LAN address
    gets here, since only 127.0.0.1 is rewritten.
    """
    client, founder = env

    with with_token(app):
        with answering({'ip': '192.168.1.1', 'bogon': True}):
            assert ip2location('192.168.1.1') == {}


def test_a_location_already_known_is_not_asked_for_again(app, env):
    """The answer is kept for a day. The test app's cache stores nothing, so a dict stands in for it."""
    client, founder = env
    store = {'ip_1.2.3.4': {'city': 'Leeds', 'region': 'England',
                            'country': 'GB', 'timezone': 'Europe/London'}}

    with with_token(app):
        with patch('app.auth.util.cache') as cached:
            cached.get.side_effect = store.get
            with patch('app.auth.util.get_request') as asked:
                again = ip2location('1.2.3.4')

    asked.assert_not_called()
    assert again['country'] == 'GB'


def test_a_location_just_looked_up_is_remembered(app, env):
    client, founder = env

    with with_token(app):
        with patch('app.auth.util.cache') as cached:
            cached.get.return_value = None
            with answering({'city': 'Leeds', 'region': 'England',
                            'country': 'GB', 'timezone': 'Europe/London'}):
                ip2location('1.2.3.4')

    assert cached.set.call_args.args[0] == 'ip_1.2.3.4'
    assert cached.set.call_args.kwargs['timeout'] == 86400


def test_the_country_header_is_taken_when_it_is_configured(app, env):
    """A proxy that already knows the country puts it in a header."""
    client, founder = env

    with with_token(app, COUNTRY_SOURCE_HEADER='CF-IPCountry'):
        with app.test_request_context('/', headers={'CF-IPCountry': 'GB'}):
            with patch('app.auth.util.get_request') as asked:
                assert get_country('1.2.3.4') == 'GB'

    asked.assert_not_called()


def test_no_address_answers_with_the_fallback(app, env):
    client, founder = env

    with with_token(app):
        with app.test_request_context('/'):
            assert get_country('   ', fallback='XX') == 'XX'
            assert get_country(None, fallback='XX') == 'XX'


def test_a_country_that_cannot_be_looked_up_is_the_fallback(app, env):
    client, founder = env

    with with_token(app):
        with app.test_request_context('/'):
            with patch('app.auth.util.get_request',
                       side_effect=httpx.HTTPError('boom')):
                assert get_country('1.2.3.4', fallback='XX') == 'XX'


def test_an_instance_nobody_administers(app, env):
    client, founder = env
    give_role(founder, 4, 'Admin')
    founder.last_seen = utcnow_a_month_ago()
    db.session.commit()

    assert no_admins_logged_in_recently() is True


def utcnow_a_month_ago():
    from datetime import timedelta

    from app.utils import utcnow
    return utcnow() - timedelta(days=30)


def test_an_admin_who_was_here_this_week(app, env):
    client, founder = env
    give_role(founder, 4, 'Admin')

    assert no_admins_logged_in_recently() is False


def test_a_staff_member_who_was_here_this_week(app, env):
    """Staff count as somebody watching the site."""
    client, founder = env
    give_role(founder, 4, 'Admin')
    founder.last_seen = utcnow_a_month_ago()
    staff = make_user(instance(), 'staff', local=True)
    grant_role(staff, staff_role())
    db.session.commit()

    assert no_admins_logged_in_recently() is False


def test_an_admin_who_has_never_logged_in_has_not_logged_in_recently(app, env):
    """`last_seen` can be NULL. This runs on the registration page, where an exception would stop every sign-up."""
    client, founder = env
    give_role(founder, 4, 'Admin')
    founder.last_seen = None
    db.session.commit()

    assert no_admins_logged_in_recently() is True


def test_a_staff_member_who_has_never_logged_in_either(app, env):
    client, founder = env
    give_role(founder, 4, 'Admin')
    founder.last_seen = utcnow_a_month_ago()
    staff = make_user(instance(), 'staff', local=True)
    grant_role(staff, staff_role())
    staff.last_seen = None
    db.session.commit()

    assert no_admins_logged_in_recently() is True


def an_application(name='applicant', verified=True):
    """A new local account and its application, already in the queue."""
    applicant = make_user(instance(), name, local=True)
    applicant.verified = verified
    db.session.commit()
    application = UserRegistration(user_id=applicant.id, answer='because',
                                   status=0)
    db.session.add(application)
    db.session.commit()
    return application


def test_the_admins_are_told(app, env):
    client, founder = env
    give_role(founder, 4, 'Admin')

    notify_admins_of_registration(an_application())
    db.session.commit()

    assert Notification.query.filter_by(user_id=founder.id).count() == 1
    assert founder.unread_notifications == 1


def test_the_holders_of_approve_registrations_are_told(app, env):
    """The seeded Staff role holds that permission."""
    client, founder = env
    give_role(founder, 4, 'Admin')
    staff = make_user(instance(), 'staff', local=True)
    grant_role(staff, staff_role())

    notify_admins_of_registration(an_application())
    db.session.commit()

    assert Notification.query.filter_by(user_id=staff.id).count() == 1


def test_a_role_without_approve_registrations_is_not_told(app, env):
    client, founder = env
    give_role(founder, 4, 'Admin')
    staff = make_user(instance(), 'staff', local=True)
    staff_without = staff_role()
    RolePermission.query.filter_by(role_id=staff_without.id, permission='approve registrations').delete()
    db.session.commit()
    grant_role(staff, staff_without)

    notify_admins_of_registration(an_application())
    db.session.commit()

    assert Notification.query.filter_by(user_id=staff.id).count() == 0


def test_somebody_who_is_both_is_told_once(app, env):
    """The founder of a small site is often both."""
    client, founder = env
    give_role(founder, 4, 'Admin')
    grant_role(founder, staff_role())

    notify_admins_of_registration(an_application())
    db.session.commit()

    assert Notification.query.filter_by(user_id=founder.id).count() == 1
    assert founder.unread_notifications == 1


def test_the_plugins_are_told_too(app, env):
    client, founder = env

    with patch('app.auth.util.plugins.fire_hook') as fired:
        application = an_application()
        notify_admins_of_registration(application)

    assert fired.call_args.args == ('new_registration_for_approval',
                                    application)


def test_an_application_waits_for_the_email_to_be_verified(app, env):
    """Status -1 means the address is not proved yet, so nobody is asked to look at the application."""
    client, founder = env
    give_role(founder, 4, 'Admin')
    applicant = make_user(instance(), 'applicant', local=True)
    applicant.verified = False
    db.session.commit()

    with patch('app.auth.util.get_setting', return_value=True):
        application = create_registration_application(applicant, 'because')
    db.session.commit()

    assert application.status == -1
    assert Notification.query.filter_by(user_id=founder.id).count() == 0


def test_a_verified_application_goes_straight_to_the_queue(app, env):
    client, founder = env
    give_role(founder, 4, 'Admin')
    applicant = make_user(instance(), 'applicant', local=True)
    applicant.verified = True
    db.session.commit()

    application = create_registration_application(applicant, 'because')
    db.session.commit()

    assert application.status == 0
    assert Notification.query.filter_by(user_id=founder.id).count() == 1


def test_a_token_is_the_length_it_was_asked_for(app, env):
    client, founder = env

    assert len(random_token(16)) == 16
    assert random_token() != random_token()


def test_a_name_with_special_letters_is_normalised(app, env):
    """`ﬁ` is one character that NFKC turns into two letters."""
    client, founder = env
    form = MagicMock()
    form.user_name.data = 'ﬁrstperson'

    with app.test_request_context('/'):
        with patch('app.auth.util.flash') as flashed:
            normalize_username(form)

    assert form.user_name.data == 'firstperson'
    assert 'special letters' in str(flashed.call_args.args[0])


def test_an_ordinary_name_is_left_alone(app, env):
    client, founder = env
    form = MagicMock()
    form.user_name.data = 'firstperson'

    with app.test_request_context('/'):
        with patch('app.auth.util.flash') as flashed:
            normalize_username(form)

    assert form.user_name.data == 'firstperson'
    flashed.assert_not_called()


@pytest.mark.parametrize('agent,font', [
    ('Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'inter'),
    ('Mozilla/5.0 (X11; Linux x86_64)', ''),
])
def test_windows_gets_a_font_that_renders_there(app, env, agent, font):
    client, founder = env

    with app.test_request_context('/', headers={'User-Agent': agent}):
        assert get_font_preference() == font


def test_the_verification_link_is_logged_in_debug(app, env):
    """A developer with no mail server still needs the link."""
    client, founder = env
    founder.verification_token = 'a-token'
    db.session.commit()

    with app.test_request_context('/'):
        with patch('app.auth.util.send_verification_email'):
            with patch.dict(app.config, {'DEBUG': True}):
                with patch.object(app.logger, 'info') as logged:
                    send_email_verification(founder)

    assert 'a-token' in logged.call_args.args[0]


def test_the_link_is_not_logged_otherwise(app, env):
    client, founder = env

    with app.test_request_context('/'):
        with patch('app.auth.util.send_verification_email') as sent:
            with patch.dict(app.config, {'DEBUG': False}):
                with patch.object(app.logger, 'info') as logged:
                    send_email_verification(founder)

    sent.assert_called_once()
    logged.assert_not_called()


def test_an_application_is_checked_against_the_ban_lists(app, env):
    client, founder = env
    applicant = make_user(instance(), 'applicant', local=True)
    applicant.verified = True
    db.session.commit()
    form = MagicMock()
    form.question.data = 'because'

    with app.test_request_context('/'):
        with patch('app.auth.util.get_setting', return_value='ban.example'):
            with patch('app.auth.util.task_selector') as task:
                response = handle_user_application(applicant, form)

    assert response.headers['Location'] == '/auth/please_wait'
    assert task.call_args.args[0] == 'check_application'


def test_an_instance_with_no_ban_lists_asks_nobody(app, env):
    client, founder = env
    applicant = make_user(instance(), 'applicant', local=True)
    applicant.verified = True
    db.session.commit()
    form = MagicMock()
    form.question.data = 'because'

    with app.test_request_context('/'):
        with patch('app.auth.util.get_setting') as setting:
            setting.side_effect = lambda name, default=None: (
                '' if name == 'ban_check_servers' else default)
            with patch('app.auth.util.task_selector') as task:
                handle_user_application(applicant, form)

    task.assert_not_called()


def test_an_applicant_whose_email_is_unproved_is_sent_to_check_it(app, env):
    client, founder = env
    applicant = make_user(instance(), 'applicant', local=True)
    applicant.verified = False
    db.session.commit()
    form = MagicMock()
    form.question.data = 'because'

    with app.test_request_context('/'):
        with patch('app.auth.util.get_setting', return_value=True):
            response = handle_user_application(applicant, form)

    assert response.headers['Location'] == '/auth/check_email'


def test_the_application_question_is_asked_as_written(app, env):
    """The question is Markdown, and the label carries it rendered."""
    client, founder = env
    site = db.session.get(Site, 1)
    site.registration_mode = 'RequireApplication'
    site.application_question = 'Why do you want **in**?'
    db.session.commit()
    form = MagicMock()

    with app.test_request_context('/'):
        from flask import g
        g.site = db.session.get(Site, 1)
        with patch('app.auth.util.render_template', return_value='rendered'):
            render_registration_form(form)

    assert '<strong>in</strong>' in str(form.question.label.text)


class AForm:
    """A form with real attributes. `render_registration_form` does `del form.terms`, which a MagicMock would swallow.
    """

    def __init__(self):
        self.terms = 'the terms box'
        self.question = MagicMock()


def test_the_terms_box_is_dropped_when_there_are_no_terms(app, env):
    client, founder = env
    form = AForm()

    with app.test_request_context('/'):
        from flask import g
        g.site = db.session.get(Site, 1)
        with patch('app.auth.util.render_template', return_value='rendered'):
            render_registration_form(form)

    assert not hasattr(form, 'terms')


def test_the_terms_box_stays_when_there_are_terms(app, env):
    client, founder = env
    db.session.get(Site, 1).tos_url = 'https://example.com/terms'
    db.session.commit()
    form = AForm()

    with app.test_request_context('/'):
        from flask import g
        g.site = db.session.get(Site, 1)
        with patch('app.auth.util.render_template', return_value='rendered'):
            render_registration_form(form)

    assert form.terms == 'the terms box'


def test_the_registration_form_is_handed_the_site(app, env):
    client, founder = env
    form = MagicMock()

    with app.test_request_context('/'):
        from flask import g
        g.site = db.session.get(Site, 1)
        with patch('app.auth.util.render_template',
                   return_value='rendered') as rendered:
            render_registration_form(form)

    assert rendered.call_args.kwargs['site'] is g.site


@pytest.mark.parametrize('low_bandwidth,expected', [(True, '1'), (False, '0')])
def test_the_bandwidth_choice_is_remembered(app, env, low_bandwidth, expected):
    client, founder = env

    with app.test_request_context('/'):
        response = app.response_class('ok')
        configure_bandwidth_cookies(response, low_bandwidth)

    assert f'low_bandwidth={expected}' in response.headers['Set-Cookie']


def test_an_ldap_account_is_created_verified(app, env):
    """The directory has already vouched for the account, so there is no address to verify."""
    client, founder = env

    with app.test_request_context('/'):
        from flask import g
        g.site = db.session.get(Site, 1)
        with patch('app.auth.util.finalize_user_setup'):
            user = create_new_user_from_ldap('newcomer',
                                             'newcomer@example.com',
                                             'a-password', '127.0.0.1')

    assert user.verified is True
    assert user.banned is False
    assert user.check_password('a-password')


def test_an_ldap_account_on_a_warning_instance_sees_everything(app, env):
    client, founder = env

    with app.test_request_context('/'):
        from flask import g
        g.site = db.session.get(Site, 1)
        with patch.dict(app.config, {'CONTENT_WARNING': True}):
            with patch('app.auth.util.finalize_user_setup'):
                user = create_new_user_from_ldap('newcomer',
                                                 'newcomer@example.com',
                                                 'a-password', '127.0.0.1')

    assert user.hide_nsfw == 0


def register(client, **overrides):
    data = {'user_name': 'newperson', 'email': '',
            'real_email': 'new@example.com', 'password': 'a-good-password',
            'password2': 'a-good-password', 'timezone': 'UTC',
            'submit': 'Register'}
    data.update(overrides)
    return client.post('/auth/register', data=data)


def no_captcha():
    """Use this around every post of the registration form, which otherwise refuses it for want of a captcha."""
    return patch('app.auth.forms.captcha_enabled', return_value=False)


def verification(on):
    """Set whether the site verifies email addresses, leaving every other setting at its default."""
    def setting(name, default=None):
        return on if name == 'email_verification' else default
    return patch('app.auth.util.get_setting', side_effect=setting)


def test_an_instance_that_verifies_addresses_sends_you_to_your_inbox(app, env):
    client, founder = env

    with no_captcha():
        with verification(True):
            with patch('app.auth.util.send_email_verification') as sent:
                with patch('app.auth.util.sync_user_with_ldap'):
                    response = register(client)

    assert response.headers['Location'] == '/auth/check_email'
    sent.assert_called_once()
    assert User.query.filter_by(user_name='newperson').first().verified is False


def test_an_instance_that_does_not_sends_you_to_onboarding(app, env):
    client, founder = env

    with no_captcha():
        with verification(False):
            with patch('app.auth.util.finalize_user_setup') as setup:
                with patch('app.auth.util.sync_user_with_ldap'):
                    response = register(client)

    assert response.headers['Location'] == '/auth/filter_selection'
    made = User.query.filter_by(user_name='newperson').first()
    assert made.verified is True
    setup.assert_called_once()


def test_the_directory_is_written_once_per_registration(app, env):
    """Each extra sync would be another bind, search and modify on the directory server."""
    client, founder = env

    with no_captcha():
        with verification(False):
            with patch('app.auth.util.finalize_user_setup'):
                with patch('app.auth.util.sync_user_to_ldap') as wrote:
                    register(client)

    assert wrote.call_count == 1


def test_a_directory_that_refuses_does_not_stop_a_registration(app, env):
    """The local account is made whatever the directory says, and the failure is logged."""
    client, founder = env

    with no_captcha():
        with verification(False):
            with patch('app.auth.util.finalize_user_setup'):
                with patch('app.auth.util.sync_user_to_ldap',
                           side_effect=Exception('directory is down')):
                    with patch.object(app.logger, 'error') as logged:
                        response = register(client)

    assert response.headers['Location'] == '/auth/filter_selection'
    assert 'LDAP sync failed' in logged.call_args.args[0]


def test_a_warning_instance_registers_you_seeing_everything(app, env):
    client, founder = env

    with no_captcha():
        with verification(False):
            with patch.dict(app.config, {'CONTENT_WARNING': True}):
                with patch('app.auth.util.finalize_user_setup'):
                    with patch('app.auth.util.sync_user_with_ldap'):
                        register(client)

    assert User.query.filter_by(user_name='newperson').first().hide_nsfw == 0


def test_a_safe_next_page_is_taken_as_it_is(app, env):
    """`next` comes from the URL, so only a path on this site is used. The next test covers the other kind."""
    from app.auth.util import determine_next_page

    client, founder = env

    with app.test_request_context('/auth/login?next=/somewhere'):
        assert determine_next_page() == '/somewhere'


def test_an_off_origin_next_page_is_dropped(app, env):
    from app.auth.util import determine_next_page

    client, founder = env
    founder.finished_onboarding = True
    db.session.commit()

    with app.test_request_context('/auth/login?next=https://evil.example/'):
        with patch('app.auth.util.current_user', founder):
            assert determine_next_page() == '/home'


def test_somebody_who_has_not_onboarded_is_sent_to_do_it(app, env):
    from app.auth.util import determine_next_page

    client, founder = env
    founder.finished_onboarding = False
    db.session.commit()

    with app.test_request_context('/auth/login'):
        with patch('app.auth.util.current_user', founder):
            assert determine_next_page() == '/auth/filter_selection'


def test_a_login_records_where_and_when(app, env):
    from app.auth.util import update_user_session

    client, founder = env
    founder.timezone = None
    db.session.commit()
    form = MagicMock()
    form.timezone.data = 'Europe/London'

    with app.test_request_context('/'):
        update_user_session(founder, '1.2.3.4', 'GB', form.timezone.data)

    assert founder.ip_address == '1.2.3.4'
    assert founder.ip_address_country == 'GB'
    assert founder.timezone == 'Europe/London'
    assert founder.last_seen is not None


def test_a_timezone_already_known_is_not_overwritten(app, env):
    from app.auth.util import update_user_session

    client, founder = env
    founder.timezone = 'Europe/Berlin'
    founder.ip_address_country = 'DE'
    db.session.commit()
    form = MagicMock()
    form.timezone.data = 'Europe/London'

    with app.test_request_context('/'):
        update_user_session(founder, '1.2.3.4', '', form.timezone.data)

    assert founder.timezone == 'Europe/Berlin'
    assert founder.ip_address_country == 'DE'


def test_the_login_form_carries_the_configured_providers(app, env):
    from app.auth.util import render_login_form

    client, founder = env

    with app.test_request_context('/'):
        with patch('app.auth.util.render_template',
                   return_value='rendered') as rendered:
            render_login_form(MagicMock())

    assert set(rendered.call_args.kwargs) >= {'google_oauth', 'mastodon_oauth',
                                              'discord_oauth'}


def test_a_registration_that_needs_approval_waits(app, env):
    """The account exists and its application is filed, but nobody is signed in."""
    client, founder = env
    site = db.session.get(Site, 1)
    site.registration_mode = 'RequireApplication'
    site.application_question = 'Why do you want to join?'
    db.session.commit()

    with no_captcha():
        with verification(False):
            with patch('app.auth.util.sync_user_with_ldap'):
                response = register(client, question='because I would like to')

    assert response.headers['Location'] == '/auth/please_wait'
    made = User.query.filter_by(user_name='newperson').first()
    assert UserRegistration.query.filter_by(user_id=made.id).first() is not None


def test_an_account_still_waiting_is_not_signed_in(app, env):
    """Neither an unverified account nor one waiting for approval is set up or signed in."""
    from app.auth.util import finalize_user_registration

    client, founder = env
    applicant = make_user(instance(), 'applicant', local=True)
    applicant.verified = False
    db.session.commit()

    with app.test_request_context('/'):
        with patch('app.auth.util.finalize_user_setup') as setup:
            with patch('app.auth.util.login_user') as logged_in:
                finalize_user_registration(applicant, MagicMock())

    setup.assert_not_called()
    logged_in.assert_not_called()


def test_a_door_somebody_else_already_closed_is_left_alone(app, env):
    """`g.site` is a copy, so it can still say Open after another worker has closed the row. Nothing is written then,
    and the cached copy is kept.
    """
    from app.auth.util import handle_abandoned_open_instance

    client, founder = env
    db.session.get(Site, 1).registration_mode = 'Closed'
    db.session.commit()

    with app.test_request_context('/'):
        from flask import g
        g.site = db.session.get(Site, 1)
        g.site.registration_mode = 'Open'
        with patch('app.auth.util.no_admins_logged_in_recently',
                   return_value=True):
            with patch('app.auth.util.cache') as cached:
                handle_abandoned_open_instance()

    cached.delete_memoized.assert_not_called()


def test_verifying_an_address_for_somebody_already_in_communities(app, env):
    """An account that has joined something skips onboarding."""
    client, founder = env
    person = make_user(instance(), 'person', local=True)
    person.verified = False
    person.verification_token = 'a-token'
    person.private_key = 'a-key'
    db.session.commit()
    make_community_member(person, make_community('general'))
    person.finished_onboarding = True
    db.session.commit()

    response = client.get('/auth/verify_email/a-token')

    assert response.headers['Location'] == '/home'
    assert person.verified is True


def test_a_resend_keeps_the_token_the_account_already_has(app, env):
    """A new token would break the link already in somebody's inbox."""
    client, founder = env
    person = make_user(instance(), 'person', local=True)
    person.email = 'person@example.com'
    person.verification_token = 'the-first-token'
    db.session.commit()

    with patch('app.auth.util.send_email_verification'):
        client.post('/auth/resend_email', data={'email': 'person@example.com',
                                                'submit': 'Resend'})

    assert person.verification_token == 'the-first-token'


def test_an_account_with_no_token_is_given_one(app, env):
    """An account made through OAuth has an empty token, and a link needs one."""
    client, founder = env
    person = make_user(instance(), 'person', local=True)
    person.email = 'person@example.com'
    person.verification_token = ''
    db.session.commit()

    with patch('app.auth.util.send_email_verification'):
        client.post('/auth/resend_email', data={'email': 'person@example.com',
                                                'submit': 'Resend'})

    assert len(person.verification_token) == 16


@pytest.mark.parametrize('provider', ['google', 'mastodon', 'discord'])
def test_connecting_a_provider_asks_it_for_an_authorization(app, env,
                                                            provider):
    """The provider is told which callback to come back to."""
    client, founder = env
    signed_in = app.test_client()
    with signed_in.session_transaction() as session:
        session['_user_id'] = str(founder.id)
        session['_fresh'] = True

    with patch('app.auth.routes.oauth') as fake:
        fake_provider = getattr(fake, provider)
        fake_provider.authorize_redirect.return_value = 'off you go'
        signed_in.get(f'/auth/{provider}_connect')

    assert fake_provider.authorize_redirect.call_args.kwargs['redirect_uri'] \
        .endswith(f'/auth/{provider}_connect_callback')
