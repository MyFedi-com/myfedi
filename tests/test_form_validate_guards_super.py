"""The video, image, edit image, event and poll forms of app/community/forms.py have a `validate()` of their own or an
inherited one, which must obey what `super().validate()` answers.

`super().validate()` runs every field's own validators, and the CSRF check with them. Nothing else checks CSRF for these
forms, as the app registers no `CSRFProtect`, so an override that dropped the answer would drop CSRF protection too.

When the base validators refuse, the override's own check does not run, so its error shows only on the next submission.

The submissions start complete, and a refusal test changes one thing, or two where it tests which error is shown. An
incomplete one could be refused for another reason.
"""

from contextlib import contextmanager
from datetime import timedelta
from io import BytesIO

import pytest
from flask import g, request
from flask_wtf.csrf import generate_csrf
from werkzeug.datastructures import MultiDict

from app import db
from app.community.forms import (CreateEventForm, CreateImageForm, CreatePollForm, CreateVideoForm,
                                 EditImageForm)
from app.models import Language, Site, utcnow
from tests.factories import make_community, make_domain, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')

# get_timezones() drops every zone without a '/', so plain 'UTC' is not a choice.
TZ = 'Europe/London'

# Nothing decodes it, as the chan image filter is off by default.
PNG_BYTES = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
             b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01'
             b'\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82')


@pytest.fixture
def post_env(db_session, site):
    """The community and the language that a post form has to name. The instance and a user come first, as
    make_community points at id 1 of each.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'formowner', local=True)
    community = make_community('formguard')
    language = Language(code='en', name='English')
    db.session.add(language)
    db.session.commit()
    return community, language


def base_data(post_env):
    """A complete, valid submission of the fields all five forms share. Every SelectField is given, even an optional
    one: `pre_validate` runs before the validators and refuses a missing value as 'Not a valid choice'.
    """
    community, language = post_env
    return {
        'communities': str(community.id),
        'title': 'An entirely ordinary post title',
        'language_id': str(language.id),
        'timezone': TZ,
        'repeat': 'none',
    }


def video_data(post_env, url='https://videoguard.example/watch'):
    return {**base_data(post_env), 'video_url': url}


def image_data(post_env, filename='photo.png', payload=None):
    return {**base_data(post_env),
            'image_file': (BytesIO(PNG_BYTES if payload is None else payload), filename)}


def event_data(post_env, **overrides):
    start = utcnow() + timedelta(days=1)
    end = start + timedelta(hours=2)
    data = {**base_data(post_env),
            'start_datetime': start.strftime('%Y-%m-%dT%H:%M'),
            'end_datetime': end.strftime('%Y-%m-%dT%H:%M'),
            'event_timezone': TZ,
            'join_mode': 'free',
            'max_attendees': '10',
            'irl_address': '1 Test Street',
            'irl_city': 'Testville',
            'irl_country': 'Testland'}
    data.update(overrides)
    return data


def poll_data(post_env, **overrides):
    data = {**base_data(post_env), 'mode': 'single', 'finish_in': '30m'}
    for i in range(1, 16):
        data[f'choice_{i}'] = ''
    data['choice_1'] = 'First option'
    data['choice_2'] = 'Second option'
    data.update(overrides)
    return data


# Each form under test, with the builder of a valid submission to it.
FORMS = {
    'CreateVideoForm': (CreateVideoForm, video_data),
    'CreateImageForm': (CreateImageForm, image_data),
    'EditImageForm': (EditImageForm, image_data),
    'CreateEventForm': (CreateEventForm, event_data),
    'CreatePollForm': (CreatePollForm, poll_data),
}


@contextmanager
def submitted(app, form_cls, data, post_env, formdata=None):
    """A POST of `data`, as the constructed form. The request stays open for the caller's `validate()`, as some
    overrides read `request.files`.

    It sets what the request and the route would: `g.site`, which before_request does not fill in a bare request
    context, and the lists of choices.
    """
    community, language = post_env
    with app.test_request_context('/', method='POST', data=data):
        g.site = db.session.get(Site, 1)
        form = form_cls() if formdata is None else form_cls(formdata=formdata)
        form.communities.choices = [(community.id, community.title)]
        form.language_id.choices = [(language.id, language.name)]
        form.flair.choices = []
        yield form


@contextmanager
def csrf_on(app):
    """CSRF on for one test. TestConfig turns it off and `app` lasts the whole session, so it is put back. Flask-WTF
    reads the flag when a form is built.
    """
    original = app.config['WTF_CSRF_ENABLED']
    app.config['WTF_CSRF_ENABLED'] = True
    try:
        yield
    finally:
        app.config['WTF_CSRF_ENABLED'] = original


def errors_on(field):
    return [str(e) for e in field.errors]


class TestABaseValidatorFailureIsNoLongerDiscarded:
    """One base field is wrong and the rest of the submission is valid."""

    @pytest.mark.parametrize('name', list(FORMS))
    def test_a_blank_required_title_makes_the_form_invalid(self, name, app, post_env):
        form_cls, builder = FORMS[name]
        data = {**builder(post_env), 'title': ''}
        with submitted(app, form_cls, data, post_env) as form:
            valid = form.validate()
            title_errors = errors_on(form.title)
        assert valid is False, f'{name} validated a submission with no title'
        assert title_errors, f'{name} reported no error on the blank title: {title_errors}'

    @pytest.mark.parametrize('name', list(FORMS))
    def test_an_out_of_range_title_makes_the_form_invalid(self, name, app, post_env):
        form_cls, builder = FORMS[name]
        data = {**builder(post_env), 'title': 'x' * 300}
        with submitted(app, form_cls, data, post_env) as form:
            valid = form.validate()
            title_errors = errors_on(form.title)
        assert valid is False, f'{name} validated a 300-character title'
        assert title_errors

    @pytest.mark.parametrize('name', list(FORMS))
    def test_a_community_that_is_not_a_choice_makes_the_form_invalid(self, name, app, post_env):
        """The route posts to this community, and SelectField.pre_validate is the only check that the viewer was offered
        it.
        """
        form_cls, builder = FORMS[name]
        data = {**builder(post_env), 'communities': '999999'}
        with submitted(app, form_cls, data, post_env) as form:
            valid = form.validate()
            community_errors = errors_on(form.communities)
        assert valid is False, f'{name} validated an unoffered community id'
        assert community_errors


class TestCsrfIsEnforcedOnceTheResultIsGuarded:
    """The token is a real signed one, in a real session. The accepted submission shows that the forms do not refuse
    everything.
    """

    @pytest.mark.parametrize('name', list(FORMS))
    def test_a_submission_with_no_csrf_token_is_refused(self, name, app, post_env):
        form_cls, builder = FORMS[name]
        with csrf_on(app):
            with submitted(app, form_cls, builder(post_env), post_env) as form:
                valid = form.validate()
                csrf_errors = errors_on(form.csrf_token)
        assert valid is False, f'{name} validated a submission carrying no CSRF token'
        assert any('CSRF' in e or 'token' in e.lower() for e in csrf_errors), \
            f'expected a CSRF complaint on {name}, got {csrf_errors}'

    @pytest.mark.parametrize('name', list(FORMS))
    def test_a_submission_carrying_a_valid_csrf_token_is_accepted(self, name, app, post_env):
        """`generate_csrf()` puts the raw token in the session and returns its signed form, as rendering the page does.
        The form is built from `request.form` plus the token, as the request body is fixed once the context is open.
        """
        form_cls, builder = FORMS[name]
        with csrf_on(app):
            with app.test_request_context('/', method='POST', data=builder(post_env)):
                g.site = db.session.get(Site, 1)
                combined = MultiDict(request.form)
                combined['csrf_token'] = generate_csrf()
                # Flask-WTF adds request.files only to form data it builds itself, so the uploads are copied here.
                for key in request.files:
                    combined.setlist(key, request.files.getlist(key))
                community, language = post_env
                form = form_cls(formdata=combined)
                form.communities.choices = [(community.id, community.title)]
                form.language_id.choices = [(language.id, language.name)]
                form.flair.choices = []
                valid = form.validate()
                all_errors = {k: [str(e) for e in v] for k, v in form.errors.items()}
        assert valid is True, f'{name} rejected a submission with a valid CSRF token: {all_errors}'


class TestAValidSubmissionStillValidates:
    """Guards against forms that refuse too much."""

    @pytest.mark.parametrize('name', list(FORMS))
    def test_a_complete_submission_validates(self, name, app, post_env):
        form_cls, builder = FORMS[name]
        with submitted(app, form_cls, builder(post_env), post_env) as form:
            valid = form.validate()
            all_errors = {k: [str(e) for e in v] for k, v in form.errors.items()}
        assert valid is True, f'{name} rejected a valid submission: {all_errors}'


class TestEachOverridesOwnCheckStillWorks:
    """Each submission is valid but for the one thing the override checks itself."""

    def test_a_video_from_a_banned_domain_is_still_refused(self, app, post_env, db_session):
        domain = make_domain('bannedvideo.example')
        domain.banned = True
        db.session.commit()
        data = video_data(post_env, url='https://bannedvideo.example/watch')
        with submitted(app, CreateVideoForm, data, post_env) as form:
            valid = form.validate()
            url_errors = errors_on(form.video_url)
        assert valid is False
        assert any('are not allowed' in e for e in url_errors), \
            f'expected a banned-domain error, got {url_errors}'

    def test_an_unparseable_video_url_is_still_refused(self, app, post_env, db_session):
        data = video_data(post_env, url='https://youtube.com[abc')
        with submitted(app, CreateVideoForm, data, post_env) as form:
            valid = form.validate()
            url_errors = errors_on(form.video_url)
        assert valid is False
        assert any('could not be understood' in e for e in url_errors), \
            f'expected a parse error, got {url_errors}'

    def test_an_oversized_gif_is_still_refused(self, app, post_env, db_session):
        oversized = b'GIF89a' + b'\x00' * (10 * 1024 * 1024)
        data = image_data(post_env, filename='big.gif', payload=oversized)
        with submitted(app, CreateImageForm, data, post_env) as form:
            valid = form.validate()
            file_errors = errors_on(form.image_file)
        assert valid is False
        assert any('filesize is too large' in e for e in file_errors), \
            f'expected a filesize error, got {file_errors}'

    def test_a_gif_under_the_ceiling_is_still_accepted(self, app, post_env, db_session):
        data = image_data(post_env, filename='small.gif', payload=b'GIF89a' + b'\x00' * 1024)
        with submitted(app, CreateImageForm, data, post_env) as form:
            valid = form.validate()
            file_errors = errors_on(form.image_file)
        assert valid is True, f'a small gif was refused: {file_errors}'

    def test_an_online_event_with_no_link_is_still_refused(self, app, post_env, db_session):
        data = event_data(post_env, online='y', online_link='')
        with submitted(app, CreateEventForm, data, post_env) as form:
            valid = form.validate()
            link_errors = errors_on(form.online_link)
        assert valid is False
        assert any('Online link is required' in e for e in link_errors), \
            f'expected the online-link error, got {link_errors}'

    def test_a_physical_event_with_no_city_is_still_refused(self, app, post_env, db_session):
        data = event_data(post_env, irl_city='')
        with submitted(app, CreateEventForm, data, post_env) as form:
            valid = form.validate()
            city_errors = errors_on(form.irl_city)
        assert valid is False
        assert any('City is required' in e for e in city_errors), \
            f'expected the city error, got {city_errors}'

    def test_a_repeating_poll_is_still_refused(self, app, post_env, db_session):
        data = poll_data(post_env, repeat='daily')
        with submitted(app, CreatePollForm, data, post_env) as form:
            valid = form.validate()
            repeat_errors = errors_on(form.repeat)
        assert valid is False
        assert any("scheduled more than once" in e for e in repeat_errors), \
            f'expected the repeat error, got {repeat_errors}'

    def test_a_poll_with_one_choice_is_still_refused(self, app, post_env, db_session):
        data = poll_data(post_env, choice_2='')
        with submitted(app, CreatePollForm, data, post_env) as form:
            valid = form.validate()
            choice_errors = errors_on(form.choice_2)
        assert valid is False
        assert any('at least two choices' in e for e in choice_errors), \
            f'expected the two-choice error, got {choice_errors}'

    def test_a_poll_with_no_choices_is_still_refused(self, app, post_env, db_session):
        data = poll_data(post_env, choice_1='', choice_2='')
        with submitted(app, CreatePollForm, data, post_env) as form:
            valid = form.validate()
            choice_errors = errors_on(form.choice_1)
        assert valid is False
        assert any('need options' in e for e in choice_errors), \
            f'expected the no-choices error, got {choice_errors}'

    def test_the_image_forms_still_report_a_local_image_ban(self, app, post_env, db_session):
        """The error must also refuse the form: recording it and answering True would accept the image."""
        site = db.session.get(Site, 1)
        site.allow_local_image_posts = False
        db.session.commit()
        for form_cls in (CreateImageForm, EditImageForm):
            with submitted(app, form_cls, image_data(post_env), post_env) as form:
                valid = form.validate()
                community_errors = errors_on(form.communities)
            assert any('cannot be posted to local communities' in e for e in community_errors), \
                f'{form_cls.__name__} lost the local-image check: {community_errors}'
            assert valid is False, \
                f'{form_cls.__name__} accepts a local image post while the site '\
                f'forbids one -- D1001 is back'


class TestTheEventFormsUrlFieldsAreCheckedAtAll:
    """The event form's `more_info_url` and `online_link` get the checks every other submitted URL gets: a banned domain
    and an unreadable URL are refused. WTForms finds a `validate_<field>` hook by the field's name, so a hook named for
    a field the form lacks never runs.
    """

    def test_the_form_has_no_link_url_field(self, app, post_env):
        """The two fields that need a hook of their own, and the one that would need one if it were added."""
        with submitted(app, CreateEventForm, event_data(post_env), post_env) as form:
            assert 'link_url' not in form._fields
            assert 'more_info_url' in form._fields and 'online_link' in form._fields

    def test_a_banned_domain_in_more_info_url_is_refused(self, app, post_env, db_session):
        domain = make_domain('bannedevent.example')
        domain.banned = True
        db.session.commit()
        data = event_data(post_env, more_info_url='https://bannedevent.example/details')
        with submitted(app, CreateEventForm, data, post_env) as form:
            valid = form.validate()
            errors = errors_on(form.more_info_url)
        assert valid is False
        assert any('are not allowed' in e for e in errors), \
            f'expected a banned-domain error on more_info_url, got {errors}'

    def test_a_banned_domain_in_online_link_is_refused(self, app, post_env, db_session):
        domain = make_domain('bannedevent.example')
        domain.banned = True
        db.session.commit()
        data = event_data(post_env, online='y',
                          online_link='https://bannedevent.example/call')
        with submitted(app, CreateEventForm, data, post_env) as form:
            valid = form.validate()
            errors = errors_on(form.online_link)
        assert valid is False
        assert any('are not allowed' in e for e in errors), \
            f'expected a banned-domain error on online_link, got {errors}'

    def test_an_unparseable_more_info_url_is_refused(self, app, post_env, db_session):
        data = event_data(post_env, more_info_url='https://youtube.com[abc')
        with submitted(app, CreateEventForm, data, post_env) as form:
            valid = form.validate()
            errors = errors_on(form.more_info_url)
        assert valid is False
        assert any('could not be understood' in e for e in errors), \
            f'expected a parse error on more_info_url, got {errors}'

    def test_an_unparseable_online_link_is_refused(self, app, post_env, db_session):
        data = event_data(post_env, online='y', online_link='https://youtube.com[abc')
        with submitted(app, CreateEventForm, data, post_env) as form:
            valid = form.validate()
            errors = errors_on(form.online_link)
        assert valid is False
        assert any('could not be understood' in e for e in errors), \
            f'expected a parse error on online_link, got {errors}'

    def test_ordinary_event_urls_are_still_accepted(self, app, post_env, db_session):
        data = event_data(post_env, online='y',
                          more_info_url='https://example.com:8443/details',
                          online_link='https://user@example.com/call')
        with submitted(app, CreateEventForm, data, post_env) as form:
            valid = form.validate()
            all_errors = {k: [str(e) for e in v] for k, v in form.errors.items()}
        assert valid is True, f'ordinary event URLs were refused: {all_errors}'

    def test_leaving_both_url_fields_empty_is_still_accepted(self, app, post_env, db_session):
        """Both fields are optional, and a blank one is not an unreadable URL."""
        data = event_data(post_env, more_info_url='', online_link='')
        with submitted(app, CreateEventForm, data, post_env) as form:
            valid = form.validate()
            errors = errors_on(form.more_info_url) + errors_on(form.online_link)
        assert valid is True
        assert errors == []

    def test_an_unbanned_domain_in_more_info_url_is_accepted(self, app, post_env, db_session):
        """A domain that is known here but not banned."""
        make_domain('okevent.example')
        data = event_data(post_env, more_info_url='https://okevent.example/details')
        with submitted(app, CreateEventForm, data, post_env) as form:
            valid = form.validate()
            errors = errors_on(form.more_info_url)
        assert valid is True
        assert errors == []


class TestErrorsNoLongerAccumulateAcrossTheGuard:
    """A submission wrong in a base field and in the override's own check reports the first only, on purpose."""

    def test_only_the_base_error_is_reported_for_a_doubly_invalid_submission(
            self, app, post_env, db_session):
        domain = make_domain('bannedvideo.example')
        domain.banned = True
        db.session.commit()
        data = video_data(post_env, url='https://bannedvideo.example/watch')
        data['title'] = ''
        with submitted(app, CreateVideoForm, data, post_env) as form:
            valid = form.validate()
            title_errors = errors_on(form.title)
            url_errors = errors_on(form.video_url)
        assert valid is False
        assert title_errors, 'the base-field error must still be reported'
        assert url_errors == [], \
            f'the override check should not have run after the guard, got {url_errors}'

    def test_the_domain_error_appears_once_the_base_error_is_corrected(
            self, app, post_env, db_session):
        domain = make_domain('bannedvideo.example')
        domain.banned = True
        db.session.commit()
        data = video_data(post_env, url='https://bannedvideo.example/watch')
        with submitted(app, CreateVideoForm, data, post_env) as form:
            valid = form.validate()
            url_errors = errors_on(form.video_url)
        assert valid is False
        assert any('are not allowed' in e for e in url_errors)
