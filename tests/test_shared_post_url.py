"""How `edit_post` types a post from its existing url and from a submitted one, removes the old image or video, builds
the thumbnail, and stores polls and events.

Tests call `edit_post` directly with `user=`, so they need no login or request context. `from_scratch=False` is an edit
by a user, and is what turns the clean-up of the old url, tags and poll on.

A new url gets a HEAD request (`is_image_url`) whatever its host or extension; the post's existing url gets one only
when those do not decide its type. For a new url the content type picks the arm: `image/png` takes the image arm, which
fetches no page, and `text/html` one of the others, which fetch it (the last not when the caller supplies the image url)
and need a GET route too. `http_mock` fails a test that registers a route it never calls.

Thumbnails are written under `app/static/` of the working directory, which `chdir_upload` moves to a scratch one.
"""

import linecache
import warnings
from datetime import datetime, timedelta
from io import BytesIO

import httpx
from PIL import Image
from sqlalchemy import text

from app import db
from app.constants import (
    POST_STATUS_SCHEDULED, POST_TYPE_ARTICLE, POST_TYPE_EVENT,
    POST_TYPE_IMAGE, POST_TYPE_LINK, POST_TYPE_POLL, POST_TYPE_VIDEO,
    SRC_API, SRC_WEB,
)
from app.models import (
    Domain, Event, File, Poll, PollChoice, PollChoiceVote, Role, utcnow,
)
from app.shared.post import edit_post
from app.utils import store_files_in_s3
from tests.factories import staff_role, make_community_member, make_poll_choice, make_user
from tests.test_shared_post_edit import _api_input, _make_admin, _seed, _web_form


def _opengraph_page(http_mock, url, **tags):
    """Serve `url` as an HTML page with `tags` as opengraph meta elements.

    The text/html header is needed: `parse_page` refuses anything else. A tag's '_' stands for ':', so `og_image_url`
    becomes `og:image:url`.
    """
    meta = ''.join(f'<meta property="{name.replace("_", ":")}" content="{value}">'
                   for name, value in tags.items())
    http_mock.get(url).respond(200, headers={'Content-Type': 'text/html'},
                               text=f'<html><head>{meta}</head><body></body></html>')


def _unreadable_page(http_mock, url):
    """Serve `url` as a 404, so that `opengraph_parse` finds nothing."""
    http_mock.get(url).respond(404)


def _make_is_admin(user):
    """Give `user` the built-in Admin role, which `User.is_admin()` reads."""
    _make_admin(user)


class TestExistingUrlTypeDispatch:
    """The type taken from the url the post already has. The input's url is None, so the submitted-url dispatch is
    skipped and only this one can change `post.type`.
    """

    def test_an_existing_pixelfed_url_retypes_the_post_as_image(self, db_session):
        """Decided by the host, so no HEAD request is made."""
        s = _seed(url='https://pixelfed.social/p/someone/1')

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_IMAGE

    def test_an_existing_bare_pixelfed_domain_retypes_the_post_as_image(self, db_session):
        """Without a trailing slash, as the submitted-url dispatch also accepts it."""
        s = _seed(url='https://pixelfed.social')

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_IMAGE

    def test_an_existing_loops_url_retypes_the_post_as_video(self, db_session):
        """The url has no video extension, so only its host can make it a video."""
        s = _seed(url='https://loops.video/v/abc123')

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_VIDEO

    def test_an_existing_video_extension_retypes_the_post_as_video(self, db_session):
        s = _seed(url='https://example.com/clip.mp4')

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_VIDEO

    def test_an_existing_image_url_retypes_the_post_as_image(self, db_session, http_mock):
        """The control for the test below, which differs only in the HEAD's content type."""
        http_mock.head('https://example.com/page.html').respond(
            200, headers={'Content-Type': 'image/png'})
        s = _seed(url='https://example.com/page.html')

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_IMAGE

    def test_an_existing_url_that_is_neither_video_nor_image_leaves_the_type_alone(
            self, db_session, http_mock):
        """`http_mock` fails if the HEAD is never sent, so the unchanged type is a decision and not a skipped check."""
        http_mock.head('https://example.com/page.html').respond(
            200, headers={'Content-Type': 'text/html'})
        s = _seed(url='https://example.com/page.html')

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_ARTICLE


class TestStickyPermission:
    """Who may set `sticky`. An API edit always writes False, which is also the default, so each test starts from True:
    a permitted user clears it and a refused one leaves it.

    Each test makes a second user, because `_seed()`'s user has id 1 and is always an admin.
    """

    def _seed_sticky(self):
        s = _seed()
        s.post.sticky = True
        db.session.commit()
        return s

    def test_a_plain_member_may_not_set_sticky(self, db_session):
        s = self._seed_sticky()
        outsider = make_user(s.instance, 'outsider', local=True)

        assert s.community.is_moderator(outsider) is False
        assert s.community.is_owner(outsider) is False
        assert outsider.is_admin() is False

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=outsider, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.sticky is True

    def test_a_moderator_may_set_sticky(self, db_session):
        s = self._seed_sticky()
        mod = make_user(s.instance, 'mod', local=True)
        make_community_member(mod, s.community, is_moderator=True)

        assert s.community.is_owner(mod) is False
        assert mod.is_admin() is False

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=mod, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.sticky is False

    def test_an_owner_may_set_sticky(self, db_session):
        """An owner row also counts as a moderator, so the two cannot be told apart here."""
        s = self._seed_sticky()
        owner = make_user(s.instance, 'owner', local=True)
        member = make_community_member(owner, s.community, is_moderator=False)
        member.is_owner = True
        db.session.commit()

        assert s.community.is_moderator(owner) is True  # an owner row also makes a moderator
        assert owner.is_admin() is False

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=owner, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.sticky is False

    def test_an_admin_may_set_sticky(self, db_session):
        s = self._seed_sticky()
        admin = make_user(s.instance, 'anadmin', local=True)
        _make_is_admin(admin)

        assert s.community.is_moderator(admin) is False
        assert s.community.is_owner(admin) is False
        assert admin.is_admin() is True

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=admin, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.sticky is False

    def test_staff_may_set_sticky(self, db_session):
        """The field asks `can_mod_post`, as `sticky_post` does; `is_admin()` alone would refuse staff."""
        s = self._seed_sticky()
        staffer = make_user(s.instance, 'staffer', local=True)
        staffer.roles.append(staff_role())
        db.session.commit()

        assert s.community.is_moderator(staffer) is False
        assert staffer.is_admin() is False

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=staffer, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.sticky is False


class TestScheduledGate:
    """A post scheduled for the future is held back. Driven through the web form, whose link goes in `link_url`. The
    HEAD and GET routes serve the check of that link, not the schedule.
    """

    def test_a_future_schedule_marks_the_post_scheduled(self, db_session, http_mock):
        http_mock.head('https://example.com/page').respond(
            200, headers={'Content-Type': 'text/html'})
        _unreadable_page(http_mock, 'https://example.com/page')
        s = _seed()
        future = utcnow() + timedelta(days=2)

        edit_post(_web_form(scheduled_for=future), s.post, POST_TYPE_LINK,
                  SRC_WEB, user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.status == POST_STATUS_SCHEDULED

    def test_a_schedule_already_in_the_past_does_not_mark_the_post_scheduled(
            self, db_session, http_mock):
        """The web branch of `edit_post` does not refuse a past date; only the API branch does."""
        http_mock.head('https://example.com/page').respond(
            200, headers={'Content-Type': 'text/html'})
        _unreadable_page(http_mock, 'https://example.com/page')
        s = _seed()
        past = utcnow() - timedelta(days=2)

        edit_post(_web_form(scheduled_for=past), s.post, POST_TYPE_LINK,
                  SRC_WEB, user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.status != POST_STATUS_SCHEDULED


class TestOldImageTeardown:
    """A new url removes the post's old `File` and its picture. Submitting `url=None` for a post that has a url is what
    changes it. `chdir_upload` puts the relative media path under `tmp_path`.
    """

    def test_a_url_change_deletes_the_old_image_from_disk(self, db_session, chdir_upload):
        """The file on disk is what is checked: `post.image_id` is cleared whether or not a file was deleted."""
        s = _seed(url='https://example.com/clip.mp4')
        target = chdir_upload / 'app' / 'static' / 'media' / 'posts' / 'ab' / 'cd'
        target.mkdir(parents=True)
        on_disk = target / 'old_image_longname.png'   # a stem as long as ours: a shorter one is never removed
        Image.new('RGB', (8, 8), (1, 2, 3)).save(on_disk, format='PNG')
        old = File(source_url='https://example.com/old.png',
                   file_path=str(on_disk.relative_to(chdir_upload)))
        db.session.add(old)
        db.session.commit()
        s.post.image_id = old.id
        db.session.commit()
        assert on_disk.exists()

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=s.user, from_scratch=False)

        db.session.refresh(s.post)
        assert not on_disk.exists()
        assert s.post.image_id is None

    def test_a_dangling_image_id_is_cleared_without_a_delete(self, db_session, chdir_upload):
        """A concurrent edit can hold an `image_id` whose `File` another request has just deleted, so the lookup may
        find nothing. The foreign key forbids storing that state, so its triggers are turned off for one transaction to
        build it. The unrelated file must survive.
        """
        s = _seed(url='https://example.com/clip.mp4')
        target = chdir_upload / 'app' / 'static' / 'media' / 'posts' / 'ef' / 'gh'
        target.mkdir(parents=True)
        bystander = target / 'unrelated.png'
        Image.new('RGB', (8, 8), (4, 5, 6)).save(bystander, format='PNG')

        db.session.commit()
        db.session.execute(text('SET LOCAL session_replication_role = replica'))
        db.session.execute(text('UPDATE post SET image_id = 999999 WHERE id = :pid'),
                           {'pid': s.post.id})
        db.session.commit()
        db.session.refresh(s.post)

        assert s.post.image_id == 999999
        assert db.session.get(File, 999999) is None

        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=s.user, from_scratch=False)

        db.session.refresh(s.post)
        assert s.post.image_id is None
        assert bystander.exists()
        assert db.session.get(File, 999999) is None


class _RecordingDeleteFromS3:
    """Stands in for the `delete_from_s3` task. Direct calls and `.delay()` calls are kept in separate lists."""

    def __init__(self):
        self.direct = []
        self.delayed = []

    def __call__(self, urls):
        self.direct.append(urls)

    def delay(self, urls):
        self.delayed.append(urls)


S3_HOST = 's3.example.com'
S3_VIDEO_URL = f'https://{S3_HOST}/posts/ab/cd/vid.mp4'


class TestS3VideoTeardown:
    """A new url deletes the old video from S3 when the post is a video, S3 is configured and the url is on the S3 host.
    Each refusal test makes one of the three false and asserts the others are true.

    The task is read from its module at each call, so it is patched there.
    """

    def _configure(self, app, monkeypatch, recorder, s3_on=True):
        monkeypatch.setitem(app.config, 'S3_PUBLIC_URL', S3_HOST)
        monkeypatch.setitem(app.config, 'S3_ACCESS_KEY', 'k' if s3_on else '')
        monkeypatch.setitem(app.config, 'S3_ACCESS_SECRET', 's' if s3_on else '')
        monkeypatch.setitem(app.config, 'S3_ENDPOINT', 'e' if s3_on else '')
        monkeypatch.setattr('app.shared.tasks.s3.delete_from_s3',
                            recorder, raising=True)

    def test_a_video_on_s3_is_queued_for_deletion(self, db_session, app, monkeypatch):
        """Also the control for `test_a_hostless_url_skips_the_domain_decrement`: a url with a host creates a `Domain`
        and lowers its count.
        """
        rec = _RecordingDeleteFromS3()
        self._configure(app, monkeypatch, rec)
        s = _seed(url=S3_VIDEO_URL)
        assert app.debug is False
        assert Domain.query.count() == 0

        edit_post(_api_input(), s.post, POST_TYPE_VIDEO, SRC_API,
                  user=s.user, from_scratch=False)

        assert rec.delayed == [[S3_VIDEO_URL]]
        assert rec.direct == []
        assert {(d.name, d.post_count) for d in Domain.query.all()} == {(S3_HOST, -1)}

    def test_debug_mode_deletes_from_s3_inline(self, db_session, app, monkeypatch):
        """`app.debug` reads `config['DEBUG']`."""
        rec = _RecordingDeleteFromS3()
        self._configure(app, monkeypatch, rec)
        monkeypatch.setitem(app.config, 'DEBUG', True)
        s = _seed(url=S3_VIDEO_URL)
        assert app.debug is True

        edit_post(_api_input(), s.post, POST_TYPE_VIDEO, SRC_API,
                  user=s.user, from_scratch=False)

        assert rec.direct == [[S3_VIDEO_URL]]
        assert rec.delayed == []

    def test_a_non_video_post_on_s3_is_not_deleted(self, db_session, app, monkeypatch, http_mock):
        rec = _RecordingDeleteFromS3()
        self._configure(app, monkeypatch, rec)
        image_url = f'https://{S3_HOST}/posts/ab/cd/pic.png'
        http_mock.head(image_url).respond(200, headers={'Content-Type': 'image/png'})
        s = _seed(url=image_url)

        assert store_files_in_s3() is True
        assert image_url.startswith(f'https://{S3_HOST}')

        edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API,
                  user=s.user, from_scratch=False)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_IMAGE
        assert rec.direct == [] and rec.delayed == []

    def test_a_video_is_not_deleted_when_s3_is_not_configured(self, db_session, app, monkeypatch):
        """`S3_PUBLIC_URL` stays set, so only the missing keys refuse it."""
        rec = _RecordingDeleteFromS3()
        self._configure(app, monkeypatch, rec, s3_on=False)
        s = _seed(url=S3_VIDEO_URL)

        assert store_files_in_s3() is False
        assert S3_VIDEO_URL.startswith(f'https://{S3_HOST}')

        edit_post(_api_input(), s.post, POST_TYPE_VIDEO, SRC_API,
                  user=s.user, from_scratch=False)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_VIDEO
        assert rec.direct == [] and rec.delayed == []

    def test_a_video_hosted_elsewhere_is_not_deleted_from_s3(self, db_session, app, monkeypatch):
        """`S3_PUBLIC_URL` is empty by default, which would make the prefix `https://` and match every url."""
        rec = _RecordingDeleteFromS3()
        self._configure(app, monkeypatch, rec)
        other_url = 'https://elsewhere.example.com/posts/vid.mp4'
        s = _seed(url=other_url)

        assert store_files_in_s3() is True
        assert not other_url.startswith(f'https://{S3_HOST}')
        assert other_url.startswith('https://')  # it would match with S3_PUBLIC_URL unset

        edit_post(_api_input(), s.post, POST_TYPE_VIDEO, SRC_API,
                  user=s.user, from_scratch=False)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_VIDEO
        assert rec.direct == [] and rec.delayed == []

    def test_a_hostless_url_skips_the_domain_decrement(self, db_session, app, monkeypatch):
        """A relative url has no host, so no `Domain` is created or lowered."""
        rec = _RecordingDeleteFromS3()
        self._configure(app, monkeypatch, rec, s3_on=False)
        s = _seed(url='/relative/clip.mp4')
        assert Domain.query.count() == 0

        edit_post(_api_input(), s.post, POST_TYPE_VIDEO, SRC_API,
                  user=s.user, from_scratch=False)

        assert rec.direct == [] and rec.delayed == []
        assert Domain.query.count() == 0
        db.session.refresh(s.post)
        assert s.post.url == '/relative/clip.mp4'


class _RecordingMakeImageSizes:
    """Records `make_image_sizes` calls: the sizes passed are the only difference between a banner and a thumbnail.
    Patch it as `app.shared.post.make_image_sizes`. It also stops the real task, which would fetch the image.
    """

    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))


PAGE_URL = 'https://example.com/thing'

SEEDED_OLD_URL = 'https://loops.video/v/old'


class TestImageArmEventBanner:
    """A submitted image url becomes an event's banner, or any other post's picture.

    The first two tests differ only in `type`, and pass the same `event` dict so that a check on the event data instead
    of the type would show. Their post starts with a loops.video url: a cleared url is then a change, and the old url
    types the post VIDEO, so IMAGE can only come from the submitted one.
    """

    def test_an_event_with_an_image_url_keeps_no_url_and_gets_a_banner(
            self, db_session, http_mock, monkeypatch):
        """The url is cleared because the picture is a banner, and the sizes are the banner's."""
        rec = _RecordingMakeImageSizes()
        monkeypatch.setattr('app.shared.post.make_image_sizes', rec)
        http_mock.head(PAGE_URL).respond(200, headers={'Content-Type': 'image/png'})
        s = _seed(url=SEEDED_OLD_URL)

        edit_post(_api_input(url=PAGE_URL,
                             event={'start': '2030-01-01T09:00:00Z',
                                    'end': '2030-01-01T10:00:00Z'}),
                  s.post, POST_TYPE_EVENT, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.url is None
        assert s.post.image_id is not None
        assert len(rec.calls) == 1
        assert s.community.low_quality is False
        assert rec.calls[0] == ((s.post.image_id, 170, 2000, 'posts', False), {})

    def test_a_non_event_with_an_image_url_keeps_the_url_and_gets_a_thumbnail(
            self, db_session, http_mock, monkeypatch):
        """The control for the test above, with only the type changed."""
        rec = _RecordingMakeImageSizes()
        monkeypatch.setattr('app.shared.post.make_image_sizes', rec)
        http_mock.head(PAGE_URL).respond(200, headers={'Content-Type': 'image/png'})
        s = _seed(url=SEEDED_OLD_URL)

        edit_post(_api_input(url=PAGE_URL,
                             event={'start': '2030-01-01T09:00:00Z',
                                    'end': '2030-01-01T10:00:00Z'}),
                  s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.url == PAGE_URL
        assert s.post.type == POST_TYPE_IMAGE
        assert len(rec.calls) == 1
        assert s.community.low_quality is False
        assert rec.calls[0] == ((s.post.image_id, 512, 1200, 'posts', False), {})

    # The two tests below set `low_quality`, which defaults to False, to show it is passed on. They are separate from
    # the pair above, where `type` must be the only thing that varies.

    def test_a_low_quality_community_reaches_the_event_banner_call(
            self, db_session, http_mock, monkeypatch):
        rec = _RecordingMakeImageSizes()
        monkeypatch.setattr('app.shared.post.make_image_sizes', rec)
        http_mock.head(PAGE_URL).respond(200, headers={'Content-Type': 'image/png'})
        s = _seed()
        s.community.low_quality = True
        db.session.commit()

        edit_post(_api_input(url=PAGE_URL,
                             event={'start': '2030-01-01T09:00:00Z',
                                    'end': '2030-01-01T10:00:00Z'}),
                  s.post, POST_TYPE_EVENT, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.community.low_quality is True
        assert len(rec.calls) == 1
        assert rec.calls[0] == ((s.post.image_id, 170, 2000, 'posts', True), {})

    def test_a_low_quality_community_reaches_the_thumbnail_call(
            self, db_session, http_mock, monkeypatch):
        rec = _RecordingMakeImageSizes()
        monkeypatch.setattr('app.shared.post.make_image_sizes', rec)
        http_mock.head(PAGE_URL).respond(200, headers={'Content-Type': 'image/png'})
        s = _seed()
        s.community.low_quality = True
        db.session.commit()

        edit_post(_api_input(url=PAGE_URL,
                             event={'start': '2030-01-01T09:00:00Z',
                                    'end': '2030-01-01T10:00:00Z'}),
                  s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.community.low_quality is True
        assert len(rec.calls) == 1
        assert rec.calls[0] == ((s.post.image_id, 512, 1200, 'posts', True), {})


class TestVideoHostingSiteArm:
    """An edit that keeps its url still types a video-hosting link as a video. LINK is submitted because ARTICLE is the
    column default, which would hide that nothing was written.
    """

    def test_a_youtube_url_that_did_not_change_still_retypes_the_post_as_video(
            self, db_session, http_mock):
        youtube = 'https://youtube.com/watch?v=abc123'
        http_mock.head(youtube).respond(200, headers={'Content-Type': 'text/html'})
        s = _seed(url=youtube)

        edit_post(_api_input(url=youtube), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=False)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_VIDEO

    def test_a_plain_url_that_did_not_change_leaves_the_type_alone(
            self, db_session, http_mock):
        """The control. The path holds 'watch' but not 'videos/watch', which marks a PeerTube video."""
        plain = 'https://example.com/watch-this'
        http_mock.head(plain).respond(200, headers={'Content-Type': 'text/html'})
        s = _seed(url=plain)

        edit_post(_api_input(url=plain), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=False)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_LINK


PIXELFED_URL = 'https://pixelfed.social/p/alice/1'


class TestPixelfedArm:
    """A submitted pixelfed url: typed IMAGE, with a `File` for the page's og:image and a 'Source: ' line added to the
    body.
    """

    def test_a_pixelfed_url_is_typed_as_an_image_and_keeps_its_url(
            self, db_session, http_mock):
        """The 'Source: ' suffix marks this arm: a plain image url is typed IMAGE too. The alt text is empty because the
        caller's `image_alt_text`, empty by default, replaces the og:title.
        """
        http_mock.head(PIXELFED_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, PIXELFED_URL,
                        og_image='https://cdn.example.com/shot.jpg',
                        og_title='A photo')
        s = _seed()

        edit_post(_api_input(url=PIXELFED_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_IMAGE
        assert s.post.url == PIXELFED_URL
        assert s.post.body.endswith('\n\nSource: ')
        file = db.session.get(File, s.post.image_id)
        assert file.source_url == 'https://cdn.example.com/shot.jpg'
        assert file.alt_text == ''  # the caller's empty text replaced the og:title

    def test_a_pixelfed_url_falls_back_to_og_image_url(self, db_session, http_mock):
        """The page has only `og:image:url`. Also shows that `image_alt_text` wins over the og:title."""
        http_mock.head(PIXELFED_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, PIXELFED_URL,
                        og_image_url='https://cdn.example.com/fallback.jpg',
                        og_title='Fallback')
        s = _seed()

        edit_post(_api_input(url=PIXELFED_URL, image_alt_text='supplied by the caller'),
                  s.post, POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        file = db.session.get(File, s.post.image_id)
        assert file.source_url == 'https://cdn.example.com/fallback.jpg'
        assert file.alt_text == 'supplied by the caller'

    def test_a_pixelfed_url_with_an_unreadable_page_still_keeps_its_url(
            self, db_session, http_mock):
        """The post is still typed and linked when the page cannot be read."""
        http_mock.head(PIXELFED_URL).respond(200, headers={'Content-Type': 'text/html'})
        _unreadable_page(http_mock, PIXELFED_URL)
        s = _seed()

        edit_post(_api_input(url=PIXELFED_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_IMAGE
        assert s.post.url == PIXELFED_URL
        assert s.post.body.endswith('\n\nSource: ')
        assert s.post.image_id is None
        assert File.query.count() == 0

    def test_a_readable_page_with_no_og_image_builds_no_file(
            self, db_session, http_mock):
        """A page with a title and no image. The title matters: a page with no tags at all gives an empty dict, which
        stops the code one check earlier.
        """
        http_mock.head(PIXELFED_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, PIXELFED_URL, og_title='Only a title')
        s = _seed()

        edit_post(_api_input(url=PIXELFED_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_IMAGE
        assert s.post.url == PIXELFED_URL
        assert s.post.body.endswith('\n\nSource: ')
        assert s.post.image_id is None
        assert File.query.count() == 0

    def test_a_site_relative_og_image_is_not_turned_into_a_file(
            self, db_session, http_mock):
        """A path that starts with '/' has no host to fetch from."""
        http_mock.head(PIXELFED_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, PIXELFED_URL, og_image='/relative/shot.jpg',
                        og_title='Relative')
        s = _seed()

        edit_post(_api_input(url=PIXELFED_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.image_id is None
        assert File.query.count() == 0
        assert s.post.url == PIXELFED_URL

    def test_a_scheme_less_pixelfed_uno_url_is_not_a_pixelfed_url(
            self, db_session, http_mock):
        """A url without a scheme has no host, so it is an ordinary link.

        The HEAD route raises what httpx raises for such a url, because a mocked 200 fails in httpx's cookie handling.
        No GET is sent: `get_request` refuses the url first. The web form is used because the API refuses the url.
        """
        bare = 'pixelfed.uno/p/bob/2'
        http_mock.head(url__regex=r'.*').mock(
            side_effect=httpx.UnsupportedProtocol(
                "Request URL is missing an 'http://' or 'https://' protocol."))
        s = _seed()

        edit_post(_web_form(link_url=bare), s.post, POST_TYPE_LINK,
                  SRC_WEB, user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_LINK
        assert not s.post.body.endswith('\n\nSource: ')


LOOPS_URL = 'https://loops.video/v/clip9'


class TestLoopsArm:
    """A submitted loops.video url: typed VIDEO, with the og:image's '.jpg' rewritten to '.720p.mp4'.

    `post.url` does not tell this arm from the generic one, which stores the same value. The type does, because the
    generic arm would make this url a LINK, and so does the rewritten name.
    """

    def test_a_loops_url_is_typed_as_video_and_rewrites_the_thumbnail_to_mp4(
            self, db_session, http_mock):
        """The alt text is empty for the same reason as on the pixelfed arm: the caller's replaces the og:title."""
        http_mock.head(LOOPS_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, LOOPS_URL,
                        og_image='https://cdn.loops.example/thumb.jpg',
                        og_title='A clip')
        s = _seed()

        edit_post(_api_input(url=LOOPS_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_VIDEO
        file = db.session.get(File, s.post.image_id)
        assert file.source_url == 'https://cdn.loops.example/thumb.720p.mp4'
        assert file.alt_text == ''  # the caller's empty text replaced the og:title

    def test_a_loops_url_falls_back_to_og_image_url(self, db_session, http_mock):
        """The page has only `og:image:url`."""
        http_mock.head(LOOPS_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, LOOPS_URL,
                        og_image_url='https://cdn.loops.example/alt.jpg',
                        og_title='Fallback')
        s = _seed()

        edit_post(_api_input(url=LOOPS_URL, image_alt_text='supplied by the caller'),
                  s.post, POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        file = db.session.get(File, s.post.image_id)
        assert file.source_url == 'https://cdn.loops.example/alt.720p.mp4'
        assert file.alt_text == 'supplied by the caller'

    def test_a_loops_url_with_an_unreadable_page_is_still_typed_as_video(
            self, db_session, http_mock):
        http_mock.head(LOOPS_URL).respond(200, headers={'Content-Type': 'text/html'})
        _unreadable_page(http_mock, LOOPS_URL)
        s = _seed()

        edit_post(_api_input(url=LOOPS_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_VIDEO
        assert s.post.url == LOOPS_URL
        assert s.post.image_id is None
        assert File.query.count() == 0

    def test_a_site_relative_loops_thumbnail_is_not_turned_into_a_file(
            self, db_session, http_mock):
        http_mock.head(LOOPS_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, LOOPS_URL, og_image='/thumbs/clip9.jpg',
                        og_title='Relative')
        s = _seed()

        edit_post(_api_input(url=LOOPS_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_VIDEO
        assert s.post.image_id is None
        assert File.query.count() == 0

    def test_every_jpg_in_a_loops_thumbnail_is_rewritten(self, db_session, http_mock):
        """A '.jpg' in a directory name is rewritten too, not only the first or the last one."""
        http_mock.head(LOOPS_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, LOOPS_URL,
                        og_image='https://cdn.loops.example/a.jpg/b.jpg')
        s = _seed()

        edit_post(_api_input(url=LOOPS_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        file = db.session.get(File, s.post.image_id)
        assert file.source_url == \
            'https://cdn.loops.example/a.720p.mp4/b.720p.mp4'

    def test_a_jpg_that_is_not_the_extension_is_still_rewritten(
            self, db_session, http_mock):
        """The rewrite does not depend on the name ending in '.jpg'."""
        http_mock.head(LOOPS_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, LOOPS_URL,
                        og_image='https://cdn.loops.example/a.jpg/b.png')
        s = _seed()

        edit_post(_api_input(url=LOOPS_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_VIDEO
        file = db.session.get(File, s.post.image_id)
        assert file.source_url == 'https://cdn.loops.example/a.720p.mp4/b.png'

    def test_a_readable_loops_page_with_no_og_image_builds_no_file(
            self, db_session, http_mock):
        """As the pixelfed test of the same name: a title, so that the page is not an empty dict."""
        http_mock.head(LOOPS_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, LOOPS_URL, og_title='Only a title')
        s = _seed()

        edit_post(_api_input(url=LOOPS_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_VIDEO
        assert s.post.image_id is None
        assert File.query.count() == 0


GENERIC_URL = 'https://news.example.com/article'
THUMB_URL = 'https://cdn.example.com/lead.png'


def _png_bytes():
    """Real PNG bytes: `url_to_thumbnail_file` opens and re-encodes what it downloads."""
    buf = BytesIO()
    Image.new('RGB', (8, 8), (7, 8, 9)).save(buf, format='PNG')
    return buf.getvalue()


def _written_media(tmp_path):
    """Every file `url_to_thumbnail_file` left under `tmp_path`, the working directory `chdir_upload` set."""
    root = tmp_path / 'app' / 'static' / 'media' / 'posts'
    return sorted(p for p in root.rglob('*') if p.is_file()) if root.exists() else []


class TestGenericOpengraphArm:
    """A submitted url of any other site: the og:image is downloaded and resized, not only linked.

    `chdir_upload` is needed although nothing is uploaded, because the thumbnails go to a relative path. A test that
    reaches the download registers a third route, the GET of the og:image; one that must not reach it does not.

    The tests at the end each satisfy just one of the checks that make a url a video.
    """

    def test_a_generic_url_downloads_the_opengraph_thumbnail(
            self, db_session, http_mock, chdir_upload):
        """`file_path` and `thumbnail_path` are set only here: the pixelfed and loops arms store no more than a url. The
        alt text is the caller's, empty by default.
        """
        http_mock.head(GENERIC_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, GENERIC_URL, og_image=THUMB_URL,
                        og_title='A headline')
        http_mock.get(THUMB_URL).respond(200, headers={'Content-Type': 'image/png'},
                                         content=_png_bytes())
        s = _seed()

        edit_post(_api_input(url=GENERIC_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.url == GENERIC_URL
        assert s.post.type == POST_TYPE_LINK
        file = db.session.get(File, s.post.image_id)
        assert file.file_path.endswith('_512.webp')
        assert file.thumbnail_path is not None
        assert file.source_url == THUMB_URL
        assert file.alt_text == ''  # the caller's empty text replaced the title
        # Only the two resized files may remain: no column names the downloaded original, so nothing could delete it
        # later.
        written = _written_media(chdir_upload)
        assert len(written) == 2
        assert sorted(str(path) for path in written) == \
            sorted([str(chdir_upload / file.thumbnail_path),
                    str(chdir_upload / file.file_path)])

    def test_a_generic_url_falls_back_to_og_image_url(
            self, db_session, http_mock, chdir_upload):
        """The page has only `og:image:url`. Also shows that `image_alt_text` wins over the title."""
        http_mock.head(GENERIC_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, GENERIC_URL, og_image_url=THUMB_URL,
                        og_title='Fallback')
        http_mock.get(THUMB_URL).respond(200, headers={'Content-Type': 'image/png'},
                                         content=_png_bytes())
        s = _seed()

        edit_post(_api_input(url=GENERIC_URL, image_alt_text='supplied by the caller'),
                  s.post, POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        file = db.session.get(File, s.post.image_id)
        assert file.source_url == THUMB_URL
        assert file.file_path.endswith('_512.webp')
        assert file.alt_text == 'supplied by the caller'

    def test_a_site_relative_og_image_skips_the_download(
            self, db_session, http_mock, chdir_upload):
        """No route is registered for the thumbnail, so a download attempt would fail the test."""
        http_mock.head(GENERIC_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, GENERIC_URL, og_image='/assets/lead.png')
        s = _seed()

        edit_post(_api_input(url=GENERIC_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.image_id is None
        assert File.query.count() == 0
        assert _written_media(chdir_upload) == []
        assert s.post.url == GENERIC_URL

    def test_a_thumbnail_that_is_not_an_image_yields_no_file(
            self, db_session, http_mock, chdir_upload):
        """The download happens, and its content type is refused."""
        http_mock.head(GENERIC_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, GENERIC_URL, og_image=THUMB_URL)
        http_mock.get(THUMB_URL).respond(200, headers={'Content-Type': 'text/plain'},
                                         text='not an image')
        s = _seed()

        edit_post(_api_input(url=GENERIC_URL), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.image_id is None
        assert File.query.count() == 0
        assert _written_media(chdir_upload) == []

    def test_a_readable_generic_page_with_no_og_image_downloads_nothing(
            self, db_session, http_mock, chdir_upload):
        """As the pixelfed test of the same name. ARTICLE is submitted, so LINK can only come from this arm."""
        http_mock.head(GENERIC_URL).respond(200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, GENERIC_URL, og_title='Only a title')
        s = _seed()

        edit_post(_api_input(url=GENERIC_URL), s.post, POST_TYPE_ARTICLE, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_LINK
        assert s.post.url == GENERIC_URL
        assert s.post.image_id is None
        assert File.query.count() == 0
        assert _written_media(chdir_upload) == []

    def _drive_video(self, http_mock, url):
        """Submit `url` as a LINK whose page cannot be read, so that no thumbnail is involved, and return the post."""
        http_mock.head(url).respond(200, headers={'Content-Type': 'text/html'})
        _unreadable_page(http_mock, url)
        s = _seed()
        edit_post(_api_input(url=url), s.post, POST_TYPE_LINK, SRC_API,
                  user=s.user, from_scratch=True)
        db.session.refresh(s.post)
        return s.post

    def test_an_uppercase_video_extension_is_typed_as_video(
            self, db_session, http_mock, chdir_upload):
        """`is_video_url` ignores case; the raw suffix checks do not."""
        post = self._drive_video(http_mock, 'https://cdn.example.com/MOVIE.MP4')
        assert post.type == POST_TYPE_VIDEO

    def test_a_mov_url_is_typed_as_video(self, db_session, http_mock, chdir_upload):
        post = self._drive_video(http_mock, 'https://cdn.example.com/clip.mov')
        assert post.type == POST_TYPE_VIDEO

    def test_a_raw_mp4_suffix_outside_the_path_is_typed_as_video(
            self, db_session, http_mock, chdir_upload):
        """`is_video_url` reads only the path, and this suffix is in the fragment."""
        post = self._drive_video(http_mock, 'https://x.example/clip#b.mp4')
        assert post.type == POST_TYPE_VIDEO

    def test_a_raw_webm_suffix_outside_the_path_is_typed_as_video(
            self, db_session, http_mock, chdir_upload):
        """As above, for the other suffix check."""
        post = self._drive_video(http_mock, 'https://y.example/clip#b.webm')
        assert post.type == POST_TYPE_VIDEO

    def test_a_vimeo_url_is_typed_as_video_by_the_hosting_site_disjunct(
            self, db_session, http_mock, chdir_upload):
        post = self._drive_video(http_mock, 'https://vimeo.com/12345')
        assert post.type == POST_TYPE_VIDEO


BARE_PIXELFED_URL = 'https://pixelfed.social'


def _source_of(warning):
    """The source line a recorded warning points to, so that a test can name the statement and not its line number."""
    linecache.checkcache(warning.filename)
    return linecache.getline(warning.filename, warning.lineno).strip()


class TestPollAndEventTail:
    """The end of `edit_post`: the picture's alt text, then the poll and event rows.

    `app/shared/post.py` marks `if 'choices' in poll_data` with `pragma: no branch` and refers here for the proof.
    `poll_data` is a local that both sources build with a 'choices' key whenever it is not empty, and an empty one never
    enters the block. So the false arm cannot be reached.
    """

    def test_an_unflushed_thumbnail_still_gets_the_callers_alt_text(
            self, db_session, http_mock):
        """For a url with no path the cross-post query is skipped, so nothing has flushed and `post.image_id` is still
        None. The alt text is written through `post.image`, which does not need the id.
        """
        http_mock.head(BARE_PIXELFED_URL).respond(
            200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, BARE_PIXELFED_URL,
                        og_image='https://cdn.example.com/shot.jpg',
                        og_title='A photo')
        s = _seed()

        edit_post(_api_input(url=BARE_PIXELFED_URL,
                             image_alt_text='supplied by the caller'),
                  s.post, POST_TYPE_LINK, SRC_API, user=s.user,
                  from_scratch=True)

        db.session.refresh(s.post)
        file = db.session.get(File, s.post.image_id)
        assert file.source_url == 'https://cdn.example.com/shot.jpg'
        assert file.alt_text == 'supplied by the caller'

    def test_a_thumbnail_flushed_by_the_cross_post_query_does_get_the_alt_text(
            self, db_session, http_mock):
        """The same call with a path in the url, where the cross-post query has already flushed the `File`."""
        http_mock.head(PIXELFED_URL).respond(
            200, headers={'Content-Type': 'text/html'})
        _opengraph_page(http_mock, PIXELFED_URL,
                        og_image='https://cdn.example.com/shot.jpg',
                        og_title='A photo')
        s = _seed()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            edit_post(_api_input(url=PIXELFED_URL,
                                 image_alt_text='supplied by the caller'),
                      s.post, POST_TYPE_LINK, SRC_API, user=s.user,
                      from_scratch=True)

        assert not [w for w in caught
                    if 'fully NULL primary key' in str(w.message)
                    and w.filename.endswith('app/shared/post.py')]

        db.session.refresh(s.post)
        file = db.session.get(File, s.post.image_id)
        assert file.source_url == 'https://cdn.example.com/shot.jpg'
        assert file.alt_text == 'supplied by the caller'

    def test_a_blank_choice_is_skipped_and_the_next_one_is_still_added(
            self, db_session):
        """The good choice comes last, which shows the loop went on past the two bad ones. It is padded because the text
        is stored stripped.
        """
        s = _seed()

        edit_post(_api_input(poll={'choices': [
            {'sort_order': 1},
            {'choice_text': '   ', 'sort_order': 2},
            {'choice_text': ' kept ', 'sort_order': 3},
        ]}), s.post, POST_TYPE_POLL, SRC_API, user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        texts = {c.choice_text for c in
                 PollChoice.query.filter_by(post_id=s.post.id).all()}
        assert texts == {'kept'}

    def test_editing_a_post_that_already_has_a_poll_reuses_the_existing_row(
            self, db_session):
        """`post_id` is the primary key, so an id cannot show whether the row was reused. The seeded `end_poll` can: the
        input has none, and a new row would have None. The pixelfed url types the post IMAGE first, so POLL is written
        by the poll block.
        """
        s = _seed(url='https://pixelfed.social/p/old/1')
        db.session.add(Poll(post_id=s.post.id, mode='single',
                            end_poll=datetime(2031, 3, 4, 5, 6, 7)))
        db.session.commit()

        edit_post(_api_input(poll={'mode': 'multiple', 'choices': [
            {'choice_text': 'a', 'sort_order': 1}]}),
            s.post, POST_TYPE_POLL, SRC_API, user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_POLL  # the old url had made it IMAGE
        polls = Poll.query.filter_by(post_id=s.post.id).all()
        assert len(polls) == 1
        assert polls[0].mode == 'multiple'
        assert polls[0].end_poll == datetime(2031, 3, 4, 5, 6, 7)

    def test_editing_a_post_that_already_has_an_event_reuses_the_existing_row(
            self, db_session):
        """As the poll test above, with `start` as the column the input leaves alone."""
        s = _seed(url='https://pixelfed.social/p/old/1')
        db.session.add(Event(post_id=s.post.id,
                             start=datetime(2032, 7, 8, 9, 10, 11)))
        db.session.commit()

        edit_post(_api_input(event={'timezone': 'Europe/Berlin',
                                    'max_attendees': 5}),
                  s.post, POST_TYPE_EVENT, SRC_API, user=s.user,
                  from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_EVENT  # the old url had made it IMAGE
        events = Event.query.filter_by(post_id=s.post.id).all()
        assert len(events) == 1
        assert events[0].timezone == 'Europe/Berlin'
        assert events[0].max_attendees == 5
        assert events[0].start == datetime(2032, 7, 8, 9, 10, 11)

    def test_re_editing_a_poll_clears_the_old_choices_and_their_votes(
            self, db_session):
        """Votes are dropped with the choices, so that a poll cannot be reworded under votes already cast. The vote goes
        first: it references the choice.
        """
        s = _seed()
        db.session.add(Poll(post_id=s.post.id, mode='single'))
        db.session.commit()
        stale = make_poll_choice(s.post, 'stale', sort_order=1)
        voter = make_user(s.instance, 'voter', local=True)
        db.session.add(PollChoiceVote(choice_id=stale.id, user_id=voter.id,
                                      post_id=s.post.id))
        db.session.commit()
        assert PollChoiceVote.query.filter_by(post_id=s.post.id).count() == 1

        edit_post(_api_input(poll={'mode': 'single', 'choices': [
            {'choice_text': 'fresh', 'sort_order': 1}]}),
            s.post, POST_TYPE_POLL, SRC_API, user=s.user, from_scratch=False)

        texts = {c.choice_text for c in
                 PollChoice.query.filter_by(post_id=s.post.id).all()}
        assert texts == {'fresh'}
        assert PollChoiceVote.query.filter_by(post_id=s.post.id).count() == 0

    # The next three tests give the type without its data, or the data without its type, because both are needed to
    # build the row.

    def test_poll_data_without_the_poll_type_builds_no_poll(self, db_session):
        """IMAGE, because it is not the column default and a LINK post would need a url to federate."""
        s = _seed()

        edit_post(_api_input(poll={'mode': 'single', 'choices': [
            {'choice_text': 'a', 'sort_order': 1}]}),
            s.post, POST_TYPE_IMAGE, SRC_API, user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_IMAGE
        assert Poll.query.filter_by(post_id=s.post.id).count() == 0
        assert PollChoice.query.filter_by(post_id=s.post.id).count() == 0

    def test_the_poll_type_without_poll_data_builds_no_poll(self, db_session):
        """The row count is what decides: the type is POLL either way."""
        s = _seed()
        s.community.local_only = True
        db.session.commit()

        edit_post(_api_input(poll={}), s.post, POST_TYPE_POLL, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_POLL
        assert Poll.query.filter_by(post_id=s.post.id).count() == 0

    def test_the_event_type_without_event_data_builds_no_event(self, db_session):
        """The row count is what decides: the type is EVENT either way."""
        s = _seed()
        s.community.local_only = True
        db.session.commit()

        edit_post(_api_input(event={}), s.post, POST_TYPE_EVENT, SRC_API,
                  user=s.user, from_scratch=True)

        db.session.refresh(s.post)
        assert s.post.type == POST_TYPE_EVENT
        assert Event.query.filter_by(post_id=s.post.id).count() == 0
