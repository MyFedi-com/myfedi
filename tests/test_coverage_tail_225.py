"""The forms of app/community/forms.py: a new community's name against the feeds', the cap on invitations, and the
image form with its chan screenshot filter, which reads an upload with OCR and refuses one that looks like a 4chan
screenshot.
"""
import io
from unittest.mock import patch

import pytest
from werkzeug.datastructures import FileStorage, MultiDict

from flask import g
from flask_login import login_user

from app import db
from app.models import Feed, Site, User
from tests.factories import make_community, make_instance, make_site, make_user

HOST = 'test.piefed.local'


def _png():
    return io.BytesIO(
        b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06'
        b'\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00'
        b'\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82')


class TestAddCommunityForm:
    """A community may not take a name that a local feed holds.

    The form is bound to submitted data. With `.data` assigned afterwards it would fail on `community_name` being
    required, and the name checks would never run.
    """

    def _form(self, app, url='books', community_name='A Name'):
        from app.community.forms import AddCommunityForm

        data = MultiDict({'community_name': community_name, 'url': url,
                          'description': '', 'posting_warning': '', 'theme': '',
                          'invitations': '0'})
        creator = User()   # names are checked on the creator's domain: none stamped, so the default
        with app.test_request_context('/', method='POST', data=data):
            login_user(creator)
            form = AddCommunityForm(formdata=data)
            form.theme.choices = [('', 'None')]
            form.languages.choices = []
            accepted = form.validate()
            return accepted, [str(m) for m in form.url.errors]

    def test_a_form_its_own_validators_refuse_never_reaches_the_name_checks(self, app,
                                                                           db_session):
        accepted, errors = self._form(app, community_name='')

        assert accepted is False
        assert errors == [], 'the url checks ran, so :53 did not return first'

    def test_a_name_a_local_feed_already_holds_is_refused(self, app, db_session):
        make_site()
        instance = make_instance(HOST, software='piefed')
        user = make_user(instance, 'feedowner', local=True)
        feed = Feed(name='books', title='Books', user_id=user.id, machine_name='books',
                    ap_id=None)
        db.session.add(feed)
        db.session.commit()

        accepted, errors = self._form(app, url='books')

        assert accepted is False
        assert errors == ['This name is in use already.']

    def test_a_name_no_feed_holds_is_accepted(self, app, db_session):
        make_site()
        instance = make_instance(HOST, software='piefed')
        make_user(instance, 'someone', local=True)
        db.session.commit()

        accepted, errors = self._form(app, url='unusedname')

        assert accepted is True, errors

    def test_a_remote_feed_with_the_same_name_does_not_collide(self, app, db_session):
        """A remote feed called "books" must not block a local community of that name."""
        make_site()
        instance = make_instance('peer.example')
        user = make_user(instance, 'remoteowner')
        feed = Feed(name='books', title='Books', user_id=user.id, machine_name='books',
                    ap_id='https://peer.example/f/books')
        db.session.add(feed)
        db.session.commit()

        accepted, errors = self._form(app, url='books')

        assert accepted is True, errors


class TestTheInvitationCap:
    """Two caps apply: `MAX_INVITATIONS` counts the recipients, and a later one of 50 counts lines, blank ones
    included. A paste of mostly empty lines passes the first and meets the second.
    """

    def _validate(self, app, text):
        from app.community.forms import InviteCommunityForm

        with app.test_request_context('/'):
            form = InviteCommunityForm()
            field = form.to
            field.data = text
            return form.validate_to(field)

    def test_sixty_blank_lines_around_three_addresses_is_refused(self, app):
        from wtforms.validators import ValidationError

        text = '\n'.join(['a@example.test', '', '', 'b@example.test'] + [''] * 55
                         + ['c@example.test'])
        assert len([line for line in text.split('\n') if line.strip()]) == 3
        assert len(text.split('\n')) > 50

        with pytest.raises(ValidationError, match='Maximum of 50 at a time'):
            self._validate(app, text)

    def test_more_than_twenty_addresses_is_refused_by_the_earlier_cap(self, app):
        """The first cap answers, so the test above reaches the second one."""
        from wtforms.validators import ValidationError

        text = '\n'.join(f'user{n}@example.test' for n in range(25))

        with pytest.raises(ValidationError, match='no more than 20 people'):
            self._validate(app, text)

    def test_a_short_list_is_accepted(self, app):
        assert self._validate(app, 'a@example.test\nb@example.test') is None


@pytest.fixture
def image_env(app, db_session):
    from types import SimpleNamespace

    instance = make_instance(HOST, software='piefed')
    user = make_user(instance, 'imager', local=True)
    community = make_community('probeland')
    db.session.commit()
    return SimpleNamespace(app=app, user=user, community=community, instance=instance)


def _image_form(env, filename='photo.png', content=None, **overrides):
    from app.community.forms import CreateImageForm

    data = {'title': 'a title', 'body': '', 'language_id': '1', 'timezone': 'UTC',
            'communities': str(env.community.id)}
    data.update(overrides)
    data['image_file'] = (content or _png(), filename)
    with env.app.test_request_context('/', method='POST', data=data,
                                      content_type='multipart/form-data'):
        # validate_nsfw reads g.site, which before_request sets and a test_request_context does not. With no row it is
        # an unsaved Site().
        g.site = db.session.get(Site, 1) or Site()
        form = CreateImageForm()
        form.language_id.choices = [(1, 'English')]
        form.timezone.choices = [('UTC', 'UTC')]
        form.communities.choices = [(env.community.id, 'probeland')]
        return form, form.validate()


def test_an_upload_with_no_site_row_uses_a_blank_site(image_env):
    """A fresh install may get here before its Site row exists."""
    assert db.session.get(Site, 1) is None

    form, valid = _image_form(image_env)

    assert valid is True


class TestTheChanImageFilter:
    """With `enable_chan_image_filter` on, the upload is read by tesseract. Where that program is not installed,
    pytesseract raises `TesseractNotFoundError`, an OSError that is not a FileNotFoundError. It must not break every
    image upload.
    """

    @pytest.fixture
    def filtering(self, image_env):
        site = make_site()
        site.enable_chan_image_filter = True
        db.session.commit()
        return image_env

    def test_a_png_upload_survives_a_missing_tesseract(self, filtering):
        form, valid = _image_form(filtering)

        assert valid is True

    @pytest.mark.parametrize('filename, read', [('photo.avif', False), ('photo.png', True)])
    def test_an_avif_upload_is_let_through_unread(self, filtering, filename, read):
        """It may be animated. The PNG is the control: the same text in it is refused."""
        with patch('app.community.forms.pytesseract.image_to_string',
                   return_value='Anonymous 12/01/26 No.12345') as ocr:
            form, valid = _image_form(filtering, filename=filename)

        assert ocr.called is read
        assert valid is not read

    def test_the_filter_is_off_by_default_which_is_why_nobody_hit_this(self, image_env):
        site = make_site()
        db.session.commit()

        assert not site.enable_chan_image_filter
        form, valid = _image_form(image_env)
        assert valid is True

    @pytest.mark.parametrize('failure', ['missing file', 'not an image', 'no tesseract'])
    def test_each_ocr_failure_degrades_to_off(self, filtering, failure):
        """OCR that cannot run reads as no text, so the image is let through. The second half, where the OCR answers
        with the markers, shows that it is reached.
        """
        import pytesseract
        from PIL import UnidentifiedImageError

        from app.community.forms import is_chan_screenshot

        raised = {'missing file': FileNotFoundError('gone'),
                  'not an image': UnidentifiedImageError('what is this'),
                  'no tesseract': pytesseract.TesseractNotFoundError()}[failure]
        with filtering.app.test_request_context('/'):
            g.site = db.session.get(Site, 1)
            upload = FileStorage(_png(), filename='photo.png')
            with patch('app.community.forms.pytesseract.image_to_string', side_effect=raised):
                assert is_chan_screenshot(upload) is False
            with patch('app.community.forms.pytesseract.image_to_string',
                       return_value='Anonymous 12/01/26 No.12345'):
                assert is_chan_screenshot(upload) is True


def test_a_chan_screenshot_is_refused_on_the_image_field(image_env):
    """The message is appended to `image_file.errors` after `super().validate()`, which has made it a list by then."""
    site = make_site()
    site.enable_chan_image_filter = True
    db.session.commit()

    with patch('app.community.forms.pytesseract.image_to_string', return_value='Anonymous 12/01/26 No.12345'):
        form, valid = _image_form(image_env)

    assert valid is False
    assert form.image_file.errors == ['This image is from 4chan.']
