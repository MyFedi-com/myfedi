"""The two moderation decisions `make_image_sizes_async` takes while resizing an image from a peer: labelling its posts
AI-generated from the C2PA manifest, and reporting 4chan-style screenshots in toxic communities to user 1, by local OCR
or a detection service. Also what the task declines to process.
"""
import io
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.constants import NOTIF_REPORT
from app.models import File, Notification, Post, Site
from tests.factories import make_community, make_community_member, make_post, make_user


def a_png(size=(8, 8)):
    """A real PNG, because Pillow opens it for real."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.new('RGB', size, (10, 20, 30)).save(buffer, format='PNG')
    return buffer.getvalue()


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.enable_chan_image_filter = False
    g.site = site
    db.session.commit()
    return SimpleNamespace(app=app, site=site, baseline=api_baseline)


@pytest.fixture
def seeded(env):
    community = make_community('imageland')
    author = make_user(env.baseline.instance_local, 'imageauthor', local=True)
    admin = env.baseline.user1
    db.session.commit()
    make_community_member(author, community)
    image = File(source_url='https://peer.example/meme.png')
    db.session.add(image)
    db.session.commit()
    post = make_post(community, author, ap_id='https://peer.example/p/1',
                     title='a post with a picture')
    post.image_id = image.id
    db.session.commit()
    env.community = community
    env.author = author
    env.admin = admin
    env.image = image
    env.post = post
    return env


def _response(content, content_type='image/png', status=200):
    return SimpleNamespace(status_code=status,
                           headers={'content-type': content_type},
                           content=content,
                           close=lambda: None)


def _run(env, *, content=None, content_type='image/png', directory='posts',
         toxic=False, c2pa=None, ocr=None, ocr_error=None):
    """Run the task with the download, the C2PA reading and the OCR replaced. Pillow, the thumbnailing and the file
    writes run for real; `clean_media` removes the files.
    """
    from app.shared import post_images as util

    created = []
    ocr_calls = []

    def fake_ocr(image, *args, **kwargs):
        ocr_calls.append(image)
        if ocr_error is not None:
            raise ocr_error
        return ocr if ocr is not None else ''

    with patch.object(util, 'get_request',
                      return_value=_response(content if content is not None else a_png(),
                                             content_type=content_type)), \
            patch.object(util, 'inspect_image_c2pa',
                         return_value=c2pa if c2pa is not None
                         else {'c2pa': {'present': False, 'ai_generated': False,
                                        'creator': None, 'software': None}}), \
            patch.object(util.pytesseract, 'image_to_string', fake_ocr):
        util.make_image_sizes_async(env.image.id, 50, 120, directory, toxic)

    db.session.expire_all()
    return SimpleNamespace(ocr_calls=ocr_calls, created=created)


@pytest.fixture(autouse=True)
def clean_media():
    """Delete the files the task wrote. Their names are random, so it compares the directories before and after."""
    before = set()
    for root in ('app/static/media/posts', 'app/static/media/probes'):
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                before.add(os.path.join(dirpath, name))
    yield
    for root in ('app/static/media/posts', 'app/static/media/probes'):
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                path = os.path.join(dirpath, name)
                if path not in before:
                    os.unlink(path)


class TestLabellingAnImageAsAiGenerated:
    """The manifest is read only for post images, and the label goes to every post using the image."""

    AI = {'c2pa': {'present': True, 'ai_generated': True, 'creator': 'Some Model',
                   'software': None}}
    NOT_AI = {'c2pa': {'present': True, 'ai_generated': False, 'creator': 'A Camera',
                       'software': None}}

    def test_a_generated_image_labels_its_post(self, seeded):
        _run(seeded, c2pa=self.AI)

        assert db.session.get(Post, seeded.post.id).ai_generated is True

    def test_a_photograph_does_not(self, seeded):
        """A wrong label would sit on somebody's own photograph."""
        _run(seeded, c2pa=self.NOT_AI)

        assert db.session.get(Post, seeded.post.id).ai_generated is False

    def test_every_post_using_the_image_is_labelled(self, seeded):
        other = make_post(seeded.community, seeded.author,
                          ap_id='https://peer.example/p/2', title='the same picture again')
        other.image_id = seeded.image.id
        db.session.commit()

        _run(seeded, c2pa=self.AI)

        assert db.session.get(Post, other.id).ai_generated is True

    def test_an_image_with_no_manifest_reading_is_not_labelled(self, seeded):
        """An empty reading is no claim either way."""
        _run(seeded, c2pa={})

        assert db.session.get(Post, seeded.post.id).ai_generated is False

    def test_an_avatar_is_not_inspected(self, seeded):
        """The same task resizes avatars and community icons."""
        _run(seeded, c2pa=self.AI, directory='probes')

        assert db.session.get(Post, seeded.post.id).ai_generated is False


class TestTheChanImageFilter:
    """OCR runs only when the site has the filter on, the community is toxic and `ALLOW_4CHAN` is unset. The text must
    then hold `Anonymous` and `No.` before anybody is notified.
    """

    SCREENSHOT = 'Anonymous 01/02/26(Fri)12:00:00 No.123456789'

    @pytest.fixture
    def filtered(self, seeded, monkeypatch):
        seeded.site.enable_chan_image_filter = True
        db.session.commit()
        monkeypatch.delenv('ALLOW_4CHAN', raising=False)
        return seeded

    def _notifications(self):
        return Notification.query.filter_by(
            subtype='post_with_suspicious_image').all()

    def test_a_screenshot_in_a_toxic_community_is_reported(self, filtered):
        _run(filtered, toxic=True, ocr=self.SCREENSHOT)

        notification = self._notifications()[0]
        assert notification.user_id == 1
        assert notification.notif_type == NOTIF_REPORT
        assert notification.author_id == filtered.post.user_id
        assert notification.url == filtered.post.slug

    def test_the_notification_names_the_post_and_its_author(self, filtered):
        """The template reads these keys, and one that nobody writes renders as blank instead of raising."""
        _run(filtered, toxic=True, ocr=self.SCREENSHOT)

        targets = self._notifications()[0].targets
        assert targets['post_id'] == filtered.post.id
        assert targets['orig_post_title'] == 'a post with a picture'
        assert targets['suspect_user_user_name'] == filtered.author.user_name

    def test_text_that_is_not_a_screenshot_is_not_reported(self, filtered):
        """`Anonymous` alone is not enough."""
        _run(filtered, toxic=True, ocr='Anonymous donations welcome')

        assert self._notifications() == []

    def test_a_community_that_is_not_toxic_is_not_scanned(self, filtered):
        """OCR is too expensive to run on every federated image."""
        result = _run(filtered, toxic=False, ocr=self.SCREENSHOT)

        assert result.ocr_calls == []
        assert self._notifications() == []

    def test_the_filter_can_be_switched_off_by_the_site(self, seeded):
        result = _run(seeded, toxic=True, ocr=self.SCREENSHOT)

        assert result.ocr_calls == []
        assert self._notifications() == []

    def test_an_environment_opt_out_skips_the_scan(self, filtered, monkeypatch):
        """The operator's own switch, which also makes tesseract optional."""
        monkeypatch.setenv('ALLOW_4CHAN', '1')

        result = _run(filtered, toxic=True, ocr=self.SCREENSHOT)

        assert result.ocr_calls == []
        assert self._notifications() == []

    def test_a_tesseract_failure_is_swallowed(self, filtered):
        """An instance with the filter on and tesseract missing keeps ingesting images. It just does not scan them."""
        import pytesseract

        result = _run(filtered, toxic=True,
                      ocr_error=pytesseract.TesseractNotFoundError())

        assert result.ocr_calls != []
        assert self._notifications() == []
        assert db.session.get(File, filtered.image.id).width is not None


class TestTheChanDetectionService:
    """With `CHAN_DETECTION_ENDPOINT` set, the image's URL is sent to that service in place
    of the local OCR, and its answer decides: a `greentext` label above 0.8 confidence
    reports the post to user 1, as the OCR arm does."""

    ENDPOINT = 'https://detector.example/classify'

    @pytest.fixture
    def detecting(self, seeded, monkeypatch):
        seeded.site.enable_chan_image_filter = True
        db.session.commit()
        monkeypatch.delenv('ALLOW_4CHAN', raising=False)
        monkeypatch.setitem(seeded.app.config, 'CHAN_DETECTION_ENDPOINT', self.ENDPOINT)
        return seeded

    def _run(self, env, verdict):
        from app.shared import post_images

        asked = []

        def answer(url, *args, **kwargs):
            if url.startswith(self.ENDPOINT):
                asked.append(url)
                return SimpleNamespace(json=lambda: verdict, close=lambda: None)
            return _response(a_png())

        with patch.object(post_images, 'get_request', side_effect=answer), \
                patch.object(post_images, 'inspect_image_c2pa', return_value=None), \
                patch.object(post_images.pytesseract, 'image_to_string') as ocr:
            post_images.make_image_sizes_async(env.image.id, 50, 120, 'posts', True)
        db.session.expire_all()
        assert ocr.call_count == 0  # the service replaces the local OCR
        return asked

    def _notifications(self):
        return Notification.query.filter_by(subtype='post_with_suspicious_image').all()

    def test_a_confident_greentext_verdict_reports_the_post(self, detecting):
        asked = self._run(detecting, {'label': 'greentext', 'confidence': 0.95})

        assert asked == [f'{self.ENDPOINT}?url={detecting.image.source_url}']
        notification, = self._notifications()
        assert notification.user_id == 1 and notification.notif_type == NOTIF_REPORT
        assert notification.author_id == detecting.post.user_id
        assert notification.targets['post_id'] == detecting.post.id
        assert notification.targets['suspect_user_user_name'] == detecting.author.user_name

    @pytest.mark.parametrize('verdict', [{'label': 'greentext', 'confidence': 0.8},
                                         {'label': 'photo', 'confidence': 0.99},
                                         {'label': 'greentext'}],
                             ids=['not_above_the_threshold', 'another_label', 'no_confidence'])
    def test_any_other_verdict_reports_nothing(self, detecting, verdict):
        assert len(self._run(detecting, verdict)) == 1
        assert self._notifications() == []

    def test_an_image_no_post_uses_reports_nothing(self, detecting):
        """An avatar, or a post deleted since: there is no post to name."""
        detecting.post.image_id = None
        db.session.commit()

        self._run(detecting, {'label': 'greentext', 'confidence': 0.95})

        assert self._notifications() == []


class TestWhatTheTaskWillNotProcess:
    """Files that `make_image_sizes_async` leaves alone."""

    def test_a_gif_is_left_alone(self, seeded):
        """Resizing would break the animation, so nothing is even downloaded."""
        seeded.image.source_url = 'https://peer.example/meme.gif'
        db.session.commit()

        from app.shared import post_images as util

        with patch.object(util, 'get_request') as fetch:
            util.make_image_sizes_async(seeded.image.id, 50, 120, 'posts', False)

        assert fetch.call_count == 0

    def test_a_non_image_content_type_is_not_resized(self, seeded):
        """The content type is what the peer says it served."""
        _run(seeded, content=b'<html>not an image</html>', content_type='text/html')

        assert db.session.get(File, seeded.image.id).width is None

    def test_a_file_id_nobody_holds_is_harmless(self, seeded):
        """The task runs some time after it was queued."""
        from app.shared import post_images as util

        with patch.object(util, 'get_request') as fetch:
            util.make_image_sizes_async(999999, 50, 120, 'posts', False)

        assert fetch.call_count == 0


class TestTheWidthCutoffAndTheMissingSite:
    """Which images `make_image_sizes_async` scans, by their width, and what it does without a site row."""

    SCREENSHOT = 'Anonymous 01/02/26(Fri)12:00:00 No.123456789'

    @pytest.fixture
    def filtered(self, seeded, monkeypatch):
        seeded.site.enable_chan_image_filter = True
        db.session.commit()
        monkeypatch.delenv('ALLOW_4CHAN', raising=False)
        return seeded

    def test_a_large_image_is_not_scanned(self, filtered):
        """Images 2000 pixels wide or more tend to be photographs, and are the costly ones to scan."""
        result = _run(filtered, content=a_png(size=(2200, 40)), toxic=True,
                      ocr=self.SCREENSHOT)

        assert result.ocr_calls == []
        assert Notification.query.filter_by(
            subtype='post_with_suspicious_image').all() == []

    def test_an_image_just_under_the_cutoff_is_scanned(self, filtered):
        result = _run(filtered, content=a_png(size=(1999, 40)), toxic=True,
                      ocr=self.SCREENSHOT)

        assert result.ocr_calls != []
        assert Notification.query.filter_by(
            subtype='post_with_suspicious_image').all() != []

    def test_an_instance_with_no_site_row_still_reads_the_default_domains_setting(self, filtered):
        """The filter setting belongs to the default domain, not to a Site column, so the unsaved Site the task falls
        back to reads it too: the image is scanned.
        """
        from app.shared import post_images as util

        real_get = None

        def fake_get(model, ident):
            if model is Site:
                return None
            return real_get(model, ident)

        with patch.object(util, 'get_request',
                          return_value=_response(a_png())), \
                patch.object(util, 'inspect_image_c2pa',
                             return_value={'c2pa': {'present': False,
                                                    'ai_generated': False,
                                                    'creator': None, 'software': None}}), \
                patch.object(util.pytesseract, 'image_to_string',
                             return_value=self.SCREENSHOT) as ocr:
            session = util.get_task_session()
            real_get = session.get
            with patch.object(session.__class__, 'get', side_effect=fake_get,
                              autospec=False):
                with patch.object(util, 'get_task_session', return_value=session):
                    util.make_image_sizes_async(filtered.image.id, 50, 120, 'posts', True)

        assert ocr.call_count > 0
