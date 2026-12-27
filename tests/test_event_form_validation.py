"""`CreateEventForm.validate`: what an event submission is refused for.

* A start or end in the past, read in the event's timezone and compared in UTC, or a start after the end.
* An online event without a link, or a physical one without an address, a city and a country.
* A banner over 10 MB, the cap for an uploaded post image too, or any banner in a local community when the site takes no
  images there.

The form is bound inside a request context rather than sent to a route, because only the refusal is under test.
"""
import io
from contextlib import contextmanager
from datetime import timedelta

import pytest
from flask import g

from app import db
from app.community.forms import CreateEventForm, CreateImageForm
from app.models import Domain, Language, Site, utcnow
from tests.factories import make_community, make_instance, make_user

TZ = 'Europe/London'


@pytest.fixture
def post_env(db_session, site):
    """A community and a Language, the two rows any CreatePostForm submission must name before its own validators can
    run.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'formowner', local=True)
    community = make_community('eventguard')
    language = Language(code='en', name='English')
    db.session.add(language)
    db.session.commit()
    return community, language


def _event_data(post_env, **overrides):
    """The fields of a valid physical event tomorrow, with `overrides`; None leaves a field out."""
    community, language = post_env
    start = utcnow() + timedelta(days=1)
    end = start + timedelta(hours=2)
    data = {'communities': str(community.id), 'language_id': str(language.id),
            'title': 'A test event', 'body': '', 'tags': '',
            'timezone': TZ, 'repeat': 'none',
            'start_datetime': start.strftime('%Y-%m-%dT%H:%M'),
            'end_datetime': end.strftime('%Y-%m-%dT%H:%M'),
            'event_timezone': TZ, 'join_mode': 'free', 'max_attendees': '10',
            'irl_address': '1 Test Street', 'irl_city': 'Testville',
            'irl_country': 'Testland'}
    data.update(overrides)
    return {key: value for key, value in data.items() if value is not None}


@contextmanager
def submitted(app, post_env, form_cls=CreateEventForm, **overrides):
    """Bind an event submission and yield the form, with the context still open.

    `validate` reads `request.files`, so the context cannot close before the caller calls it. `g.site` is set by hand
    because a bare test_request_context runs no `before_request`, and `CreatePostForm.validate_nsfw` reads it.
    """
    community, language = post_env
    files = overrides.pop('files', None)
    data = _event_data(post_env, **overrides)
    if files:
        data.update(files)
    with app.test_request_context('/', method='POST', data=data):
        g.site = db.session.get(Site, 1)
        form = form_cls()
        form.communities.choices = [(community.id, community.title)]
        form.language_id.choices = [(language.id, language.name)]
        form.flair.choices = []
        yield form


def _errors(form):
    """Every message the form produced, to show when a form is refused that should not be."""
    return [message for field in form for message in (field.errors or [])]


def test_a_complete_physical_event_validates(app, post_env):
    """The control for every refusal below: a validator that refused everything would otherwise pass the whole file."""
    with submitted(app, post_env) as form:
        assert form.validate() is True, _errors(form)


def test_a_complete_online_event_validates(app, post_env):
    """It has no address at all, which a physical event would be refused for."""
    with submitted(app, post_env, online='y',
                   online_link='https://meet.example/room',
                   irl_address=None, irl_city=None, irl_country=None) as form:
        assert form.validate() is True, _errors(form)


class TestTheTimes:
    """The start and end: not in the past, in order, and read in the event's timezone."""
    def test_a_start_in_the_past_is_refused(self, app, post_env):
        past = utcnow() - timedelta(days=2)
        end = utcnow() + timedelta(days=1)

        with submitted(app, post_env,
                       start_datetime=past.strftime('%Y-%m-%dT%H:%M'),
                       end_datetime=end.strftime('%Y-%m-%dT%H:%M')) as form:
            valid = form.validate()
            messages = form.start_datetime.errors

        assert valid is False
        assert 'This time is in the past.' in messages

    def test_an_end_in_the_past_is_refused(self, app, post_env):
        """The end is checked against the clock too, not only against the start."""
        start = utcnow() - timedelta(days=3)
        end = utcnow() - timedelta(days=2)

        with submitted(app, post_env,
                       start_datetime=start.strftime('%Y-%m-%dT%H:%M'),
                       end_datetime=end.strftime('%Y-%m-%dT%H:%M')) as form:
            valid = form.validate()
            messages = form.end_datetime.errors

        assert valid is False
        assert 'This time is in the past.' in messages

    def test_the_end_check_can_never_be_the_only_reason(self, app, post_env):
        """The end's own check decides nothing by itself: if the end is past, either the start is past too, or it is
        after the end and the ordering refuses. The message is what matters, because it tells the submitter which field
        is wrong, so both shapes must carry it.
        """
        earlier_start = utcnow() - timedelta(days=3)
        past_end = utcnow() - timedelta(days=2)
        later_start = utcnow() + timedelta(days=1)

        with submitted(app, post_env,
                       start_datetime=earlier_start.strftime('%Y-%m-%dT%H:%M'),
                       end_datetime=past_end.strftime('%Y-%m-%dT%H:%M')) as form:
            both_past = form.validate()
            both_past_end = form.end_datetime.errors
            both_past_start = form.start_datetime.errors

        with submitted(app, post_env,
                       start_datetime=later_start.strftime('%Y-%m-%dT%H:%M'),
                       end_datetime=past_end.strftime('%Y-%m-%dT%H:%M')) as form:
            out_of_order = form.validate()
            out_of_order_end = form.end_datetime.errors
            out_of_order_start = form.start_datetime.errors

        assert both_past is False
        assert 'This time is in the past.' in both_past_end
        assert 'This time is in the past.' in both_past_start

        assert out_of_order is False
        assert 'This time is in the past.' in out_of_order_end
        assert 'Start must be less than end.' in out_of_order_start

    def test_an_end_before_the_start_is_refused(self, app, post_env):
        """Both are in the future, so only the ordering can refuse this one."""
        start = utcnow() + timedelta(days=3)
        end = utcnow() + timedelta(days=2)

        with submitted(app, post_env,
                       start_datetime=start.strftime('%Y-%m-%dT%H:%M'),
                       end_datetime=end.strftime('%Y-%m-%dT%H:%M')) as form:
            valid = form.validate()
            messages = form.start_datetime.errors

        assert valid is False
        assert 'Start must be less than end.' in messages

    def test_the_times_are_read_in_the_submitters_timezone(self, app, post_env):
        """One wall-clock string, an hour ahead of UTC now, is submitted in two zones. Fourteen hours ahead of UTC it
        names a time in the past; ten hours behind, one in the future. A comparison without the conversion would accept
        both.
        """
        from zoneinfo import ZoneInfo

        wall_clock = (utcnow() + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M')
        later = (utcnow() + timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M')

        with submitted(app, post_env, event_timezone='Pacific/Kiritimati',
                       start_datetime=wall_clock, end_datetime=later) as form:
            form.event_timezone.choices = [('Pacific/Kiritimati', 'Kiritimati')]
            valid_ahead = form.validate()
            ahead_messages = form.start_datetime.errors

        with submitted(app, post_env, event_timezone='Pacific/Honolulu',
                       start_datetime=wall_clock, end_datetime=later) as form:
            form.event_timezone.choices = [('Pacific/Honolulu', 'Honolulu')]
            valid_behind = form.validate()

        assert valid_ahead is False
        assert 'This time is in the past.' in ahead_messages
        assert valid_behind is True

        # The same reading, converted by hand: only one of the two zones puts it in the past.
        from datetime import datetime
        naive = datetime.strptime(wall_clock, '%Y-%m-%dT%H:%M')
        assert naive > utcnow()
        assert naive.replace(tzinfo=ZoneInfo('Pacific/Kiritimati')).astimezone(
            ZoneInfo('UTC')) < utcnow(naive=False)
        assert naive.replace(tzinfo=ZoneInfo('Pacific/Honolulu')).astimezone(
            ZoneInfo('UTC')) > utcnow(naive=False)


class TestWhereTheEventIs:
    """An online event needs a link and nothing else; a physical one an address, a city and a country."""
    def test_an_online_event_needs_a_link(self, app, post_env):
        with submitted(app, post_env, online='y', online_link=None) as form:
            valid = form.validate()
            messages = form.online_link.errors

        assert valid is False
        assert any('Online link is required' in str(m) for m in messages)

    def test_a_link_of_only_spaces_is_not_a_link(self, app, post_env):
        with submitted(app, post_env, online='y', online_link='   ') as form:
            valid = form.validate()
            messages = form.online_link.errors

        assert valid is False
        assert any('Online link is required' in str(m) for m in messages)

    @pytest.mark.parametrize('missing,field,message', [
        ('irl_address', 'irl_address', 'Address is required'),
        ('irl_city', 'irl_city', 'City is required'),
        ('irl_country', 'irl_country', 'Country is required'),
    ])
    def test_a_physical_event_needs_all_three(self, app, post_env, missing, field,
                                              message):
        with submitted(app, post_env, **{missing: None}) as form:
            valid = form.validate()
            messages = getattr(form, field).errors

        assert valid is False
        assert any(message in str(m) for m in messages)

    @pytest.mark.parametrize('field', ['irl_address', 'irl_city', 'irl_country'])
    def test_whitespace_is_not_an_address(self, app, post_env, field):
        with submitted(app, post_env, **{field: '   '}) as form:
            valid = form.validate()

        assert valid is False

    def test_an_online_event_needs_no_address(self, app, post_env):
        with submitted(app, post_env, online='y',
                       online_link='https://meet.example/room',
                       irl_address=None, irl_city=None, irl_country=None) as form:
            assert form.validate() is True, _errors(form)

    def test_a_physical_event_needs_no_link(self, app, post_env):
        with submitted(app, post_env, online_link=None) as form:
            assert form.validate() is True, _errors(form)


class TestTheLinks:
    """The online and more-information links pass the checks every stored post link passes: a host a browser reads
    as written (url_is_storable) and a domain no post may link to (link_refused)."""
    FIELDS = ('online_link', 'more_info_url')

    @staticmethod
    def _submit(app, post_env, field, link):
        extra = {'online': 'y', 'irl_address': None, 'irl_city': None, 'irl_country': None} \
            if field == 'online_link' else {}
        with submitted(app, post_env, **extra, **{field: link}) as form:
            return form.validate(), [str(message) for message in getattr(form, field).errors]

    @pytest.mark.parametrize('data', [None, '', '   '])
    def test_an_empty_link_passes_when_called_directly(self, data):
        class Field:
            errors = []
        field = Field()
        field.data = data
        assert (CreateEventForm.event_link_is_acceptable(field), field.errors) == (True, [])

    @pytest.mark.parametrize('field', FIELDS)
    def test_a_good_link_is_accepted(self, app, post_env, field):
        valid, messages = self._submit(app, post_env, field, 'https://soup.example/night')
        assert (valid, messages) == (True, [])

    @pytest.mark.parametrize('field', FIELDS)
    def test_a_link_to_a_banned_domain_is_refused(self, app, post_env, field):
        db.session.add(Domain(name='banned.example', banned=True))
        db.session.commit()
        assert self._submit(app, post_env, field, 'https://banned.example/x') == \
            (False, ['Links to banned.example are not allowed.'])

    @pytest.mark.parametrize('field', FIELDS)
    def test_a_link_longer_than_its_column_is_refused_and_one_at_the_limit_accepted(self, app, post_env, field):
        assert self._submit(app, post_env, field, 'https://soup.example/' + 'a' * 1004) == \
            (False, ['Links can be at most 1024 characters.'])
        assert self._submit(app, post_env, field, 'https://soup.example/' + 'a' * 1003) == (True, [])

    @pytest.mark.parametrize('field', FIELDS)
    def test_a_link_to_a_pages_dev_site_is_refused_while_the_setting_is_on(self, app, post_env, field):
        assert self._submit(app, post_env, field, 'https://soup.pages.dev/x') == \
            (False, ['Links to soup.pages.dev are not allowed.'])

    @pytest.mark.parametrize('field', FIELDS)
    @pytest.mark.parametrize('link', ['https://[broken/x', 'https://banned%2Eexample/x', 'https://\\banned.example/x',
                                      'https://banned\u3002example/x', 'https:///x'])
    def test_a_link_whose_host_a_browser_reads_otherwise_is_refused(self, app, post_env, field, link):
        assert self._submit(app, post_env, field, link) == \
            (False, ['This URL could not be understood. Please check it and try again.'])


def _image(size, name='banner.png'):
    """An upload of `size` bytes for the banner field; the form reads the size only."""
    return {'image_file': (io.BytesIO(b'x' * size), name)}


class TestTheBanner:
    """The banner's size cap, and the setting that keeps images out of local communities."""
    def test_a_banner_over_ten_megabytes_is_refused(self, app, post_env):
        with submitted(app, post_env,
                       files=_image(10 * 1024 * 1024 + 1)) as form:
            valid = form.validate()
            messages = form.image_file.errors

        assert valid is False
        assert 'This image filesize is too large.' in messages

    def test_a_banner_at_exactly_ten_megabytes_is_accepted(self, app, post_env):
        with submitted(app, post_env, files=_image(10 * 1024 * 1024)) as form:
            assert form.validate() is True, _errors(form)

    def test_a_small_banner_is_accepted(self, app, post_env):
        with submitted(app, post_env, files=_image(32)) as form:
            assert form.validate() is True, _errors(form)

    def test_the_file_is_rewound_for_whoever_reads_it_next(self, app, post_env):
        """Measuring the size leaves the stream at its end, and the route saves the same handle afterwards. Without the
        rewind an accepted banner would be written as zero bytes.
        """
        from flask import request

        with submitted(app, post_env, files=_image(64)) as form:
            assert form.validate() is True, _errors(form)
            assert request.files['image_file'].read() == b'x' * 64

    def test_a_submission_with_no_banner_is_accepted(self, app, post_env):
        """The banner is optional."""
        with submitted(app, post_env) as form:
            assert form.validate() is True, _errors(form)

    def test_a_banner_cannot_be_posted_to_a_local_community_when_disallowed(
            self, app, post_env):
        """It must refuse as well as say so."""
        community, _ = post_env
        assert community.is_local() is True
        site = db.session.get(Site, 1)
        site.allow_local_image_posts = False
        db.session.commit()

        with submitted(app, post_env, files=_image(32)) as form:
            valid = form.validate()
            messages = form.communities.errors

        assert valid is False
        assert any('Images cannot be posted to local communities' in str(m)
                   for m in messages)

    def test_the_gate_does_not_fire_when_local_image_posts_are_allowed(self, app,
                                                                      post_env):
        """The control for the setting."""
        site = db.session.get(Site, 1)
        site.allow_local_image_posts = True
        db.session.commit()

        with submitted(app, post_env, files=_image(32)) as form:
            assert form.validate() is True, _errors(form)

    def test_the_gate_does_not_fire_for_a_remote_community(self, app, post_env):
        """The community needs an `ap_id` as well as a remote profile url: without one it counts as local."""
        community, language = post_env
        community.ap_id = 'elsewhere@remote.example'
        community.ap_profile_id = 'https://remote.example/c/elsewhere'
        site = db.session.get(Site, 1)
        site.allow_local_image_posts = False
        db.session.commit()
        assert community.is_local() is False

        with submitted(app, post_env, files=_image(32)) as form:
            assert form.validate() is True, _errors(form)

    def test_a_banner_too_large_is_refused_before_the_local_gate(self, app,
                                                                post_env):
        """The order is part of the behaviour: the size is checked first, so the submitter reads one reason, not two."""
        site = db.session.get(Site, 1)
        site.allow_local_image_posts = False
        db.session.commit()

        with submitted(app, post_env,
                       files=_image(10 * 1024 * 1024 + 1)) as form:
            valid = form.validate()
            size_messages = form.image_file.errors
            gate_messages = form.communities.errors

        assert valid is False
        assert 'This image filesize is too large.' in size_messages
        assert gate_messages == []


@pytest.mark.parametrize('name', ['big.png', 'big.gif'])
def test_the_image_form_limits_every_image(app, post_env, name):
    """The image form shares the event form's cap, and it holds for every image type, not only for a GIF."""
    with submitted(app, post_env, form_cls=CreateImageForm,
                   files=_image(10 * 1024 * 1024 + 1, name=name)) as form:
        valid = form.validate()
        messages = form.image_file.errors

    assert valid is False
    assert 'This image filesize is too large.' in messages


def test_the_communities_guard_cannot_discriminate(app, post_env):
    """`if self.communities:` in the form tests the field object, which is always truthy, so it guards nothing. That is
    harmless: `communities` is required and has been validated by then, so the community exists.
    """
    community, language = post_env

    with submitted(app, post_env) as form:
        assert bool(form.communities) is True
        assert bool(form.communities.data) is True
        # An unbound field object is truthy too.
        assert bool(CreateEventForm.communities) is True
