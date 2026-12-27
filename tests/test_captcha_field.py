"""`CaptchaField`: the widget that mints a registration captcha, and the `post_validate` hook that refuses a wrong
answer.

Whether a captcha is required at all is `RegistrationForm`'s business and is tested elsewhere. Every test that mints or
checks a captcha needs `redis_double`: without it the code would reach the real, shared Redis.
"""
import re

import pytest
from flask import g
from markupsafe import Markup
from wtforms import Form, StringField
from wtforms.validators import DataRequired, ValidationError

from app import db
from app.models import Site
from app.utils import CaptchaField, create_captcha

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def env(app, db_session):
    """A public instance with `g.site` set, which the app's forms read."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    g.admin_ids = []
    db.session.commit()
    return app


class _CaptchaOnly(Form):
    """The field alone on a bare form, so a refusal can only come from it: `RegistrationForm` has other validated
    fields, and a `FlaskForm` would add CSRF.
    """
    captcha = CaptchaField('Enter captcha code below', validators=[DataRequired()])


def _solved(app, redis_double, answer=None, uuid=None, extra=None):
    """Mint a captcha, submit an answer (the right one by default) and return (validated, errors, code, uuid).
    `uuid=False` leaves the uuid out. `create_captcha` does not return the code, so it is read back from the double.
    """
    captcha = create_captcha()
    code = redis_double.get('captcha_' + captcha['uuid'])
    if isinstance(code, bytes):
        code = code.decode()

    data = {'captcha': code if answer is None else answer}
    if uuid is not False:
        data['captcha_uuid'] = captcha['uuid'] if uuid is None else uuid
    if extra:
        data.update(extra)

    with app.test_request_context('/', method='POST', data=data):
        from werkzeug.datastructures import MultiDict
        form = _CaptchaOnly(formdata=MultiDict(data))
        validated = form.validate()
        return validated, list(form.captcha.errors), code, captcha['uuid']


class TestWhatIsAccepted:
    """Which answers and uuids pass, through a whole `validate()`."""
    def test_the_right_answer_validates(self, env, redis_double):
        """The control: every refusal below is measured against it."""
        validated, errors, _, _ = _solved(env, redis_double)

        assert validated is True, errors
        assert errors == []

    def test_a_wrong_answer_is_refused(self, env, redis_double):
        validated, errors, code, _ = _solved(env, redis_double, answer='zzzz')

        assert validated is False
        assert 'Wrong Captcha text.' in errors

    def test_the_answer_is_case_insensitive(self, env, redis_double):
        """The generated code is digits only, so this shows that an upper-cased answer passes, not that letters compare
        equal.
        """
        captcha = create_captcha()
        stored = redis_double.get('captcha_' + captcha['uuid'])
        code = stored.decode() if isinstance(stored, bytes) else stored

        with env.test_request_context(
                '/', method='POST',
                data={'captcha': code.upper(), 'captcha_uuid': captcha['uuid']}):
            from werkzeug.datastructures import MultiDict
            form = _CaptchaOnly(formdata=MultiDict(
                {'captcha': code.upper(), 'captcha_uuid': captcha['uuid']}))
            assert form.validate() is True, form.captcha.errors

    def test_a_solved_captcha_cannot_be_used_twice(self, env, redis_double):
        """`decode_captcha` reads with GETDEL. Without that, one solved captcha would open any number of registrations.
        """
        captcha = create_captcha()
        stored = redis_double.get('captcha_' + captcha['uuid'])
        code = stored.decode() if isinstance(stored, bytes) else stored
        data = {'captcha': code, 'captcha_uuid': captcha['uuid']}

        from werkzeug.datastructures import MultiDict
        with env.test_request_context('/', method='POST', data=data):
            first = _CaptchaOnly(formdata=MultiDict(data)).validate()
        with env.test_request_context('/', method='POST', data=data):
            second_form = _CaptchaOnly(formdata=MultiDict(data))
            second = second_form.validate()

        assert first is True
        assert second is False
        assert 'Wrong Captcha text.' in second_form.captcha.errors

    def test_a_uuid_nobody_issued_is_refused(self, env, redis_double):
        validated, errors, _, _ = _solved(env, redis_double,
                                          uuid='a' * 24)

        assert validated is False
        assert 'Wrong Captcha text.' in errors

    @pytest.mark.parametrize('uuid', ['', 'not-a-uuid', 'a' * 23, 'a' * 25,
                                      'A' * 24 + 'b', 'zzzz' * 6])
    def test_a_uuid_that_is_not_one_is_refused(self, env, redis_double, uuid):
        """The uuid's pattern is checked before Redis is touched, so a crafted key never reaches it."""
        validated, errors, _, _ = _solved(env, redis_double, uuid=uuid)

        assert validated is False
        assert 'Wrong Captcha text.' in errors

    def test_a_submission_with_no_uuid_at_all_is_refused(self, env, redis_double):
        """The uuid comes from `request.form`, so omitting it hands `decode_captcha` None, which it must refuse rather
        than raise on.
        """
        validated, errors, _, _ = _solved(env, redis_double, uuid=False)

        assert validated is False
        assert 'Wrong Captcha text.' in errors


class TestHowItRefuses:
    """The hook's own contract with WTForms."""
    def test_it_raises_validation_error_rather_than_appending(self, env,
                                                              redis_double):
        """A WTForms hook signals by raising; appending to `field.errors` and returning would leave `validate()` True.
        The hook is called directly because `Field.validate` catches the exception.
        """
        captcha = create_captcha()
        from werkzeug.datastructures import MultiDict
        data = {'captcha': 'zzzz', 'captcha_uuid': captcha['uuid']}

        with env.test_request_context('/', method='POST', data=data):
            form = _CaptchaOnly(formdata=MultiDict(data))
            with pytest.raises(ValidationError) as refusal:
                form.captcha.post_validate(form, False)

        assert 'Wrong Captcha text.' in str(refusal.value)

    def test_it_runs_even_when_validation_has_already_stopped(self, env,
                                                             redis_double):
        """If the hook returned early on `validation_stopped`, a caller could skip the captcha by failing another
        validator on purpose.
        """
        captcha = create_captcha()
        from werkzeug.datastructures import MultiDict
        data = {'captcha': '', 'captcha_uuid': captcha['uuid']}

        with env.test_request_context('/', method='POST', data=data):
            form = _CaptchaOnly(formdata=MultiDict(data))
            validated = form.validate()
            messages = list(form.captcha.errors)

        assert validated is False
        assert any('required' in message.lower() for message in messages)
        assert 'Wrong Captcha text.' in messages

    def test_an_empty_answer_with_a_good_uuid_is_still_refused(self, env,
                                                              redis_double):
        validated, errors, _, _ = _solved(env, redis_double, answer='')

        assert validated is False
        assert 'Wrong Captcha text.' in errors


class TestTheWidget:
    """The markup a page shows, and the fresh captcha each render mints."""
    def _rendered(self, env):
        from werkzeug.datastructures import MultiDict
        with env.test_request_context('/'):
            form = _CaptchaOnly(formdata=MultiDict({}))
            return form.captcha()

    def test_it_renders_the_uuid_the_image_and_the_audio(self, env, redis_double):
        html = self._rendered(env)

        assert 'name="captcha_uuid"' in html
        assert re.search(r'name="captcha_uuid" value="[0-9a-f]{24}"', html)
        assert 'src="data:image/jpeg;base64,' in html
        assert 'src="data:audio/wav;base64,' in html

    def test_it_renders_the_text_input_too(self, env, redis_double):
        html = self._rendered(env)

        assert 'name="captcha"' in html

    def test_the_result_is_markup_and_not_escaped_into_text(self, env,
                                                            redis_double):
        """The template has no `|safe`, so a plain str would show as visible angle brackets and no captcha."""
        html = self._rendered(env)

        assert isinstance(html, Markup)
        assert '&lt;input' not in html

    def test_every_render_mints_a_new_captcha(self, env, redis_double):
        """Reusing one would leave the captcha replayable for as long as the page stayed open."""
        first = self._rendered(env)
        second = self._rendered(env)

        uuids = [re.search(r'name="captcha_uuid" value="([0-9a-f]{24})"', html)
                 .group(1) for html in (first, second)]
        assert uuids[0] != uuids[1]
        for uuid in uuids:
            assert redis_double.get('captcha_' + uuid) is not None

    def test_rendering_clears_whatever_was_typed(self, env, redis_double):
        """The old answer beside a new image would read as though it still applied."""
        from werkzeug.datastructures import MultiDict
        data = {'captcha': 'whatever', 'captcha_uuid': 'a' * 24}

        with env.test_request_context('/', method='POST', data=data):
            form = _CaptchaOnly(formdata=MultiDict(data))
            assert form.captcha.data == 'whatever'
            form.captcha()
            assert form.captcha.data == ''

    def test_the_field_is_a_string_field_with_a_text_input(self, env):
        from wtforms.widgets import TextInput

        assert issubclass(CaptchaField, StringField)
        assert isinstance(CaptchaField.widget, TextInput)


def test_the_audio_captchas_noise_takes_one_read_of_random_bytes(monkeypatch):
    """A read per sample gave the interpreter away 200,000 times: beside busy threads, registration took minutes."""
    from captcha import audio
    from app import utils
    reads = []
    real = utils.os.urandom
    monkeypatch.setattr(utils.os, 'urandom', lambda size: reads.append(size) or real(size))
    noise = audio.create_noise(50_000, 4)
    assert reads == [50_000]
    assert (type(noise), len(noise), set(noise)) == (bytearray, 50_000, {126, 127, 128, 129})


def test_the_audio_captcha_uses_that_noise(monkeypatch):
    from captcha import audio
    from app import utils
    assert audio.create_noise is utils.captcha_noise
    assert bytes(utils.AudioCaptcha().generate('2345')[:4]) == b'RIFF'
