"""The admin entry points: `admin_home`, `admin_misc` and `admin_instance_chooser`, and two sweeps over the admin
routes that check who gets in.

User 1 passes every permission check, so a refused caller here is always another user, and an admin who opens a settings
page holds only `change instance settings`."""
from datetime import datetime, timedelta

import pytest
from unittest.mock import patch

from app import db
from app.form_choices import select_choices
from app.models import CronJobLog, Language, Site, utcnow
from tests.factories import grant_permission, make_instance, make_user, staff_role

pytestmark = pytest.mark.usefixtures('site')


def _seed():
    """User 1, who passes every permission check, and an ordinary account. Returns the instance and the ordinary
    account."""
    instance = make_instance('test.piefed.local', software='piefed')
    founder = make_user(instance, 'founder', local=True)
    assert founder.id == 1
    ordinary = make_user(instance, 'ordinary', local=True)
    ordinary.verified = True
    db.session.commit()
    return instance, ordinary


def _staff(instance, name='staffer'):
    """A member holding the seeded Staff role. Any grant at all opens `admin_home`."""
    user = make_user(instance, name, local=True)
    user.verified = True
    user.roles.append(staff_role())  # a role holding nothing opens no dashboard
    db.session.commit()
    return user


def _settings_admin(instance, name='settingsadmin'):
    """An admin holding only 'change instance settings'. Not user 1, who passes every check."""
    user = make_user(instance, name, local=True)
    user.verified = True
    db.session.commit()
    assert user.id != 1
    grant_permission(user, 'change instance settings')
    return user


def _valid_misc_payload(language):
    """A SiteMiscForm submission that validates, read off the form's own fields so that it stays valid as fields are
    added.

    `formdata=None`, not a test_request_context around the form: popping a nested context removes the database session
    the rest of the test runs on, and later requests would then find nobody logged in."""
    from wtforms import IntegerField, SelectField, StringField, TextAreaField
    from wtforms.validators import NumberRange

    from app.admin.forms import SiteMiscForm

    form = SiteMiscForm(formdata=None, meta={'csrf': False})
    # Not languages_for_form(): that reads current_user, which needs a request.
    form.language_id.choices = select_choices([(language.id, language.name)])
    data = {}
    for field in form:
        if isinstance(field, SelectField):
            # Loud: without a choice the form would not validate, and the code under test would silently never run.
            assert field.choices, f'{field.name} has no choices; seed its table'
            data[field.name] = str(field.choices[0].value)
        elif isinstance(field, IntegerField):
            # From the validators, so a new field with a minimum needs no entry here.
            minimum = next((v.min for v in field.validators if isinstance(v, NumberRange) and v.min is not None), 0)
            data[field.name] = str(minimum)
        elif isinstance(field, (StringField, TextAreaField)) and field.name != 'csrf_token':
            data[field.name] = ''
    return data


def _language(code='en', name='English'):
    """SiteMiscForm needs a language to choose, and the test database has none."""
    language = Language(code=code, name=name)
    db.session.add(language)
    db.session.commit()
    return language


def login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def csrf(app, client):
    """A CSRF token that `client`'s session accepts.

    `login_required(csrf=True)` checks it whatever WTF_CSRF_ENABLED says, and before any permission check: without one a
    POST would be refused for the wrong reason."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as sess:
        sess['csrf_token'] = raw
    return token


def test_an_ordinary_account_cannot_read_the_admin_home(app, db_session):
    """The page shows the host's load, disk usage and overdue tasks, so any account at all is not enough."""
    instance, ordinary = _seed()
    client = app.test_client()
    login(client, ordinary)

    response = client.get('/admin/')

    assert response.status_code == 403


def test_an_anonymous_visitor_is_sent_to_the_login_page(app, db_session):
    _seed()
    client = app.test_client()

    response = client.get('/admin/')

    assert response.status_code == 302
    assert '/auth/login' in response.headers['Location']


def test_a_member_of_staff_can_read_the_admin_home(app, db_session):
    instance, ordinary = _seed()
    staffer = _staff(instance)
    client = app.test_client()
    login(client, staffer)

    with patch('app.admin.routes.render_template', return_value='rendered'):
        response = client.get('/admin/')

    assert response.status_code == 200


def test_an_admin_can_read_the_admin_home(app, db_session):
    from app.models import Role

    instance, ordinary = _seed()
    admin = make_user(instance, 'theadmin', local=True)
    role = Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    admin.roles.append(role)
    db.session.commit()
    client = app.test_client()
    login(client, admin)

    with patch('app.admin.routes.render_template', return_value='rendered'):
        response = client.get('/admin/')

    assert response.status_code == 200


def test_the_admin_home_reports_the_hosts_resources(app, db_session):
    instance, ordinary = _seed()
    staffer = _staff(instance)
    client = app.test_client()
    login(client, staffer)

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/')

    kwargs = render.call_args.kwargs
    assert kwargs['load1'] is not None
    assert kwargs['num_cores'] > 0
    assert 'Storage used' in kwargs['disk_usage']


@pytest.mark.parametrize('configured, expected_cores', [
    (8, 8),
    (0, None),
    (None, None),
])
def test_the_core_count_prefers_the_configured_value(app, db_session, configured,
                                                     expected_cores):
    """A configured 0 and an unset value both mean what the host has."""
    import os

    instance, ordinary = _seed()
    staffer = _staff(instance)
    client = app.test_client()
    login(client, staffer)

    with patch.dict(app.config, {'NUM_CPU': configured}):
        with patch('app.admin.routes.render_template', return_value='rendered') as render:
            client.get('/admin/')

    if expected_cores is None:
        assert render.call_args.kwargs['num_cores'] == os.cpu_count()
    else:
        assert render.call_args.kwargs['num_cores'] == expected_cores


@pytest.mark.parametrize('percent, blinks', [
    (96.0, True),
    (95.0, False),
    (10.0, False),
])
def test_a_nearly_full_disk_is_flagged(app, db_session, percent, blinks):
    """Exactly 95% must not blink."""
    import shutil

    instance, ordinary = _seed()
    staffer = _staff(instance)
    client = app.test_client()
    login(client, staffer)
    usage = shutil.disk_usage('/')
    total = usage.total
    fake = type('Usage', (), {'total': total, 'used': int(total * percent / 100)})()

    with patch('app.admin.routes.shutil.disk_usage', return_value=fake):
        with patch('app.admin.routes.render_template', return_value='rendered') as render:
            client.get('/admin/')

    assert ('blink red' in render.call_args.kwargs['disk_usage']) is blinks


def test_an_overdue_cron_task_is_reported(app, db_session):
    """An instance whose cron has stopped silently stops expiring bans and cleaning up. This is where it shows."""
    from flask import get_flashed_messages

    instance, ordinary = _seed()
    staffer = _staff(instance)
    from datetime import timedelta

    db.session.add(CronJobLog(name='daily', frequency=timedelta(days=1),
                              last_run=utcnow() - timedelta(days=3)))
    db.session.commit()
    client = app.test_client()
    login(client, staffer)

    with client:
        with patch('app.admin.routes.render_template', return_value='rendered'):
            client.get('/admin/')
            messages = get_flashed_messages()

    assert any('daily' in message for message in messages)


def test_a_cron_task_that_ran_recently_is_not_reported(app, db_session):
    from flask import get_flashed_messages

    instance, ordinary = _seed()
    staffer = _staff(instance)
    from datetime import timedelta

    db.session.add(CronJobLog(name='daily', frequency=timedelta(days=1),
                              last_run=utcnow()))
    db.session.commit()
    client = app.test_client()
    login(client, staffer)

    with client:
        with patch('app.admin.routes.render_template', return_value='rendered'):
            client.get('/admin/')
            messages = get_flashed_messages()

    assert messages == []


@pytest.mark.parametrize('endpoint, languages, expected', [
    ('https://lt.example', [{'code': 'en', 'name': 'English'}], [{'code': 'en', 'name': 'English'}]),
    ('', None, None),
])
def test_the_translation_languages_are_fetched_only_when_configured(app, db_session,
                                                                    endpoint, languages,
                                                                    expected):
    instance, ordinary = _seed()
    staffer = _staff(instance)
    client = app.test_client()
    login(client, staffer)

    with patch.dict(app.config, {'TRANSLATE_ENDPOINT': endpoint, 'TRANSLATE_KEY': 'k'}):
        with patch('app.admin.routes.LibreTranslateAPI') as api:
            api.return_value.languages.return_value = languages
            with patch('app.admin.routes.render_template', return_value='rendered') as render:
                client.get('/admin/')

    assert render.call_args.kwargs['translation_languages'] == expected
    # With no endpoint the client must not even be built: an error from it would be swallowed and give the same None.
    assert api.called is bool(endpoint)


def test_an_unreachable_translation_service_does_not_break_the_page(app, db_session):
    instance, ordinary = _seed()
    staffer = _staff(instance)
    client = app.test_client()
    login(client, staffer)

    with patch.dict(app.config, {'TRANSLATE_ENDPOINT': 'https://lt.example',
                                 'TRANSLATE_KEY': 'k'}):
        with patch('app.admin.routes.LibreTranslateAPI',
                   side_effect=RuntimeError('unreachable')):
            with patch('app.admin.routes.render_template', return_value='rendered') as render:
                response = client.get('/admin/')

    assert response.status_code == 200
    assert render.call_args.kwargs['translation_languages'] is None


def test_the_translation_status_is_cached_for_an_hour_with_a_3s_timeout(app, db_session, monkeypatch):
    """Without the cache every load of the page would wait on the translation service."""
    from cachelib import SimpleCache
    from app import cache
    from app.admin.routes import translation_service_languages

    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    instance, ordinary = _seed()
    staffer = _staff(instance)
    client = app.test_client()
    login(client, staffer)

    with patch.dict(app.config, {'TRANSLATE_ENDPOINT': 'https://lt.example', 'TRANSLATE_KEY': 'k'}):
        with patch('app.admin.routes.LibreTranslateAPI') as api:
            api.return_value.languages.return_value = [{'code': 'en', 'name': 'English'}]
            with patch('app.admin.routes.render_template', return_value='rendered') as render:
                client.get('/admin/')
                client.get('/admin/')

    assert api.return_value.languages.call_args_list == [((), {'timeout': 3})]
    assert render.call_args.kwargs['translation_languages'] == [{'code': 'en', 'name': 'English'}]
    assert translation_service_languages.cache_timeout == 3600


@pytest.mark.parametrize('query, iterations', [
    ('', '1,000,000'),
    ('?n=5000', '5,000'),
    ('?n=999999999999', '1,000,000'),
])
def test_the_perf_test_is_bounded(app, db_session, query, iterations):
    """The loop runs inside the request. The clock is fixed at one second so that the reported rate is the iteration
    count."""
    instance, ordinary = _seed()
    admin = make_user(instance, 'perfadmin', local=True)
    admin.verified = True
    db.session.commit()
    grant_permission(admin, 'change instance settings')
    client = app.test_client()
    login(client, admin)
    clock = iter([0.0, 1.0])

    with patch('time.perf_counter', side_effect=lambda: next(clock)):
        response = client.post('/admin/perf_test' + query, data={'csrf_token': csrf(app, client)})

    assert response.status_code == 200
    assert f'Iterations per second: {iterations}' in response.get_data(as_text=True)


def test_no_admin_route_answers_an_ordinary_account(app, db_session):
    """Requests every route under /admin as a verified account with no roles, so a new route without a guard fails here.
    A refusal is any answer but 200."""
    instance, ordinary = _seed()
    client = app.test_client()
    login(client, ordinary)
    token = csrf(app, client)

    reachable = []
    for rule in app.url_map.iter_rules():
        if not rule.rule.startswith('/admin'):
            continue
        methods = rule.methods - {'HEAD', 'OPTIONS'}
        path = rule.rule
        for argument in rule.arguments:
            path = path.replace(f'<int:{argument}>', '1').replace(f'<{argument}>', '1')
        if '<' in path:
            continue
        method = 'GET' if 'GET' in methods else 'POST'
        try:
            if method == 'POST':
                response = client.post(path, data={'csrf_token': token})
            else:
                response = client.get(path)
        except Exception:
            # A route that raises has not served the caller, and several raise rather than refuse.
            continue
        if response.status_code == 200:
            reachable.append(f'{method} {path} -> 200')

    assert reachable == [], (
        'these admin routes answered an account with no permissions: '
        + '; '.join(reachable))


def test_every_admin_route_sends_an_anonymous_visitor_to_the_login_page(app, db_session):
    """`@login_required` must be outermost on every admin route: with `@permission_required` outside it, a visitor is
    told permission is denied instead of being asked to log in."""
    _seed()
    client = app.test_client()

    elsewhere = []
    for rule in app.url_map.iter_rules():
        if not rule.rule.startswith('/admin'):
            continue
        methods = rule.methods - {'HEAD', 'OPTIONS'}
        path = rule.rule
        for argument in rule.arguments:
            path = path.replace(f'<int:{argument}>', '1').replace(f'<{argument}>', '1')
        if '<' in path:
            continue
        method = 'GET' if 'GET' in methods else 'POST'
        response = client.post(path) if method == 'POST' else client.get(path)
        if response.status_code != 302 or '/auth/login' not in response.headers['Location']:
            elsewhere.append(f'{method} {path} -> {response.status_code} '
                             f'{response.headers.get("Location", "")}')

    assert elsewhere == [], (
        'these admin routes did not send an anonymous visitor to log in: '
        + '; '.join(elsewhere))


def test_the_instance_chooser_needs_the_settings_permission(app, db_session):
    instance, ordinary = _seed()
    client = app.test_client()
    login(client, ordinary)

    response = client.get('/admin/instance_chooser')

    assert response.status_code == 302
    assert '/permission_denied' in response.headers['Location']


def test_the_instance_chooser_shows_the_stored_settings(app, db_session):
    """Each value stored is not the default, so a form that ignored the store would fail."""
    from app.utils import set_setting

    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    set_setting('enable_instance_chooser', True)
    set_setting('elevator_pitch', 'a friendly place')
    set_setting('number_of_admins', 3)
    set_setting('financial_stability', True)
    set_setting('daily_backups', True)
    client = app.test_client()
    login(client, admin)

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        response = client.get('/admin/instance_chooser')

    assert response.status_code == 200
    form = render.call_args.kwargs['form']
    assert form.enable_instance_chooser.data is True
    assert form.elevator_pitch.data == 'a friendly place'
    assert form.number_of_admins.data == 3


def test_the_instance_chooser_saves_what_was_submitted(app, db_session):
    from app.utils import get_setting

    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)

    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/instance_chooser',
                    data={'enable_instance_chooser': 'y', 'elevator_pitch': 'we are nice',
                          'number_of_admins': '2', 'financial_stability': 'y',
                          'daily_backups': 'y', 'submit': 'Save', 'csrf_token': token})

    assert get_setting('enable_instance_chooser', False) is True
    assert get_setting('elevator_pitch', '') == 'we are nice'
    assert get_setting('number_of_admins', 0) == 2


def test_an_empty_elevator_pitch_is_stored_as_an_empty_string(app, db_session):
    """The setting is read into a template, so a cleared field must not become None."""
    from app.utils import get_setting

    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)

    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/instance_chooser',
                    data={'elevator_pitch': '', 'number_of_admins': '0',
                          'submit': 'Save', 'csrf_token': token})

    assert get_setting('elevator_pitch', 'unset') == ''

    # Left out, not blank: only a missing key leaves the field's data None.
    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/instance_chooser',
                    data={'number_of_admins': '0', 'submit': 'Save',
                          'csrf_token': token})

    assert get_setting('elevator_pitch', 'unset') == ''


def test_the_misc_settings_need_the_settings_permission(app, db_session):
    instance, ordinary = _seed()
    client = app.test_client()
    login(client, ordinary)

    response = client.get('/admin/misc')

    assert response.status_code == 302
    assert '/permission_denied' in response.headers['Location']


def test_the_misc_settings_page_renders_for_a_settings_admin(app, db_session):
    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    client = app.test_client()
    login(client, admin)

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        response = client.get('/admin/misc')

    assert response.status_code == 200
    assert render.call_args.kwargs['form'] is not None


def test_closing_the_instance_pauses_federation_and_shuts_registration(app, db_session,
                                                                        redis_double):
    """The emergency stop: either half alone would leave the instance half closed."""
    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    # The factory's site is already 'Closed', so it has to start open.
    db.session.get(Site, 1).registration_mode = 'Open'
    db.session.commit()
    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)

    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/misc', data={'announcement': 'we are closing',
                                         'close_submit': 'Close instance',
                                         'csrf_token': token})

    db.session.expire_all()
    assert db.session.get(Site, 1).registration_mode == 'Closed'
    assert redis_double.get('pause_federation') == '666'


def test_closing_the_instance_says_what_it_did(app, db_session, redis_double):
    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)

    with patch('app.admin.routes.render_template', return_value='rendered'), \
            patch('app.admin.routes.flash') as flashed:
        client.post('/admin/misc', data={'announcement': 'we are closing',
                                         'close_submit': 'Close instance',
                                         'csrf_token': token})

    assert flashed.call_args.args[0] == ('The instance is closed: registration is closed, federation is paused and '
                                         'the announcement is shown.')


def test_closing_the_instance_publishes_the_announcement(app, db_session, redis_double):
    """Stored twice: as written, and as HTML for the banner."""
    from app.utils import get_setting

    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)

    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/misc', data={'announcement': 'we are closing',
                                         'close_submit': 'Close instance',
                                         'csrf_token': token})

    assert get_setting('announcement', '') == 'we are closing'
    assert 'we are closing' in get_setting('announcement_html', '')


def test_closing_the_instance_without_an_announcement_says_nothing(app, db_session,
                                                                    redis_double):
    """The announcement is required, so a close without one is refused whole: nothing is published and nothing is
    closed."""
    from app.utils import get_setting

    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    # The factory's site is already 'Closed', so it has to start open.
    db.session.get(Site, 1).registration_mode = 'Open'
    db.session.commit()
    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)

    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/misc', data={'announcement': '', 'close_submit': 'Close instance',
                                         'csrf_token': token})

    db.session.expire_all()
    assert db.session.get(Site, 1).registration_mode == 'Open'
    assert redis_double.get('pause_federation') is None
    assert get_setting('announcement', 'unset') == ''


def test_the_misc_settings_create_a_site_row_when_there_is_none(app, db_session):
    """The view is called directly: over HTTP, `get_site_as_dict` runs first and creates the missing row itself."""
    from flask import g, session as flask_session
    from flask_login import login_user
    from flask_wtf.csrf import generate_csrf

    from app.admin.routes import admin_misc

    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    language = _language()
    site_row = db.session.get(Site, 1)

    # login_required checks the CSRF token itself, so a direct call needs one bound to this session too.
    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']

    payload = _valid_misc_payload(language)
    payload.update({'submit': 'Save', 'csrf_token': token})

    with app.test_request_context('/admin/misc', method='POST', data=payload):
        flask_session['csrf_token'] = raw
        g.site = site_row
        login_user(admin)
        db.session.delete(site_row)
        db.session.commit()
        assert Site.query.count() == 0

        with patch('app.admin.routes.render_template', return_value='rendered') as rt:
            admin_misc()
        # If the form refused the payload, the code under test never ran.
        assert rt.call_args.kwargs['form'].errors == {}

    assert Site.query.count() == 1


def test_a_misc_settings_save_does_not_close_the_instance(app, db_session, redis_double):
    """Both forms on the page are bound to the same request body, so what tells them apart is the name of the submit
    button. If CloseInstanceForm's were also `submit`, a save with announcement text would close the instance."""
    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    language = _language()
    site = db.session.get(Site, 1)
    site.registration_mode = 'Open'
    db.session.commit()

    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)

    payload = _valid_misc_payload(language)
    # Text typed into the Danger Zone and not sent must not be enough to close the instance.
    payload.update({'submit': 'Save', 'announcement': 'draft text I typed',
                    'csrf_token': token})
    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/misc', data=payload)

    db.session.expire_all()
    assert db.session.get(Site, 1).registration_mode == 'Open'
    assert redis_double.get('pause_federation') is None


def test_a_misc_settings_save_that_omits_the_cutoff_is_refused_not_a_500(app, db_session):
    """Left out, the number is None, which the view cannot convert to an int."""
    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    language = _language()

    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)

    payload = _valid_misc_payload(language)
    del payload['read_posts_cutoff']
    payload.update({'submit': 'Save', 'csrf_token': token})
    with patch('app.admin.routes.render_template', return_value='rendered') as rt:
        response = client.post('/admin/misc', data=payload)

    assert response.status_code == 200
    assert rt.call_args.kwargs['form'].errors == {
        'read_posts_cutoff': ['This field is required.']}


def test_a_cutoff_of_zero_is_accepted(app, db_session):
    """DataRequired() would treat 0 as absent, so the field uses InputRequired()."""
    from app.utils import get_setting

    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    language = _language()

    payload = _valid_misc_payload(language)
    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)

    payload.update({'read_posts_cutoff': '0', 'submit': 'Save',
                    'csrf_token': token})
    with patch('app.admin.routes.render_template', return_value='rendered') as rt:
        client.post('/admin/misc', data=payload)

    assert rt.call_args.kwargs['form'].errors == {}
    assert get_setting('read_posts_cutoff', 180) == 0


def test_no_two_forms_on_the_misc_page_share_a_field_name(app, db_session):
    """admin_misc() binds SiteMiscForm and CloseInstanceForm to one request body, so a shared name would let one form's
    submission drive the other. This refuses any new collision."""
    from app.admin.forms import CloseInstanceForm, SiteMiscForm

    misc = set(SiteMiscForm(formdata=None, meta={'csrf': False})._fields)
    close = set(CloseInstanceForm(formdata=None, meta={'csrf': False})._fields)

    assert misc & close == set(), (
        f'fields shared between SiteMiscForm and CloseInstanceForm: '
        f'{sorted(misc & close)} -- admin_misc() binds both to one request body')


def test_a_rejected_instance_chooser_post_keeps_what_was_submitted(app, db_session):
    """A refused form must come back with what the admin typed, not the stored settings."""
    from app.utils import set_setting

    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    set_setting('elevator_pitch', 'the stored pitch')
    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)

    too_long = 'x' * 91
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.post('/admin/instance_chooser',
                    data={'elevator_pitch': too_long, 'number_of_admins': '0',
                          'submit': 'Save', 'csrf_token': token})

    form = render.call_args.kwargs['form']
    assert 'elevator_pitch' in form.errors
    assert form.elevator_pitch.data == too_long


def test_a_cron_task_due_exactly_now_is_not_yet_overdue(app, db_session):
    """utcnow() is fixed because the view calls it itself: the microseconds between the two calls would always make the
    task late."""
    frequency = timedelta(days=1)
    now = datetime(2026, 9, 20, 12, 0, 0)

    instance, ordinary = _seed()
    staffer = _staff(instance)
    db.session.add(CronJobLog(name='exactly due', frequency=frequency,
                              last_run=now - frequency))
    db.session.commit()

    client = app.test_client()
    login(client, staffer)

    with patch('app.admin.routes.utcnow', return_value=now):
        with patch('app.admin.routes.render_template', return_value='rendered'):
            with patch('app.admin.routes.flash') as flashed:
                client.get('/admin/')

    assert flashed.call_args_list == []


@pytest.mark.parametrize('posted,stored', [('y', True), (None, False)])
def test_the_default_domain_saves_whether_its_local_feeds_take_in_every_domain(app, db_session, posted, stored):
    """It is a checkbox, so a post without it means off."""
    from app.models import default_config

    instance, ordinary = _seed()
    client = app.test_client()
    login(client, _settings_admin(instance))
    payload = _valid_misc_payload(_language())
    payload.pop('local_feed_all_domains', None)
    if posted is not None:
        payload['local_feed_all_domains'] = posted
    payload.update({'submit': 'Save', 'csrf_token': csrf(app, client)})
    with patch('app.admin.routes.render_template', return_value='rendered') as rt:
        client.post('/admin/misc', data=payload)
    assert rt.call_args.kwargs['form'].errors == {}
    db.session.expire_all()
    assert default_config().local_feed_all_domains is stored
