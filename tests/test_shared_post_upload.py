"""`edit_post`'s file-upload block: a real file through save, Pillow, the size limit, the optional hash and the optional
S3 upload.

`chdir_upload` moves the working directory into `tmp_path`, because the upload directory is relative and would otherwise
be inside the source tree. An image that is accepted also needs `http_mock` with a HEAD route matched by regex:
`is_image_url` checks the new url, whose filename is random. The HEAD answers an image type, so no page is fetched and
no GET route is needed.
"""

import os
from io import BytesIO
from types import SimpleNamespace

import pillow_heif
import pytest
from PIL import Image
from werkzeug.datastructures import FileStorage

import app.shared.post as post_module
from app import db
from app.constants import COMMUNITY_KIND_VIDEO_CHANNEL, IMAGE_PIXEL_CAP, POST_STATUS_PROCESSING, POST_TYPE_ARTICLE, \
    POST_TYPE_IMAGE, POST_TYPE_VIDEO, SRC_API
from app.models import File
from app.image_cap import MAX_IMAGE_UPLOAD_BYTES
from app.shared.post import edit_post
from app.utils import get_setting, set_setting
from tests.image_samples import MALFORMED_EXIF, assert_no_metadata, jpeg_with_gps_exif, jpeg_with_malformed_exif
from tests.factories import make_community_member
from tests.test_shared_post_edit import _api_input, _seed

MEDIA_FIXTURES = os.path.join(os.path.dirname(__file__), 'fixtures', 'media')


class _RecordingS3Client:
    """Stands in for the boto3 S3 client, recording each `upload_file` call and counting `close` calls.

    `download_file` does nothing, so code that called it instead of `upload_file` fails an assertion, not with an
    AttributeError.
    """

    def __init__(self):
        self.upload_file_calls = []
        self.close_calls = 0

    def upload_file(self, *args, **kwargs):
        self.upload_file_calls.append((args, kwargs))

    def download_file(self, *args, **kwargs):
        pass

    def close(self):
        self.close_calls += 1


class _RecordingBoto3Session:
    """Stands in for `boto3.session.Session`: calling it returns itself, and `client()` always returns the same
    `_RecordingS3Client`, so a test can keep a reference before `edit_post` runs.
    """

    def __init__(self):
        self.client_instance = _RecordingS3Client()

    def __call__(self):
        return self

    def client(self, **kwargs):
        return self.client_instance


SVG_BYTES = (b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8">'
            b'<rect width="8" height="8" fill="#0a141e"/></svg>')
"""Real, minimal SVG/XML. SVG is text, not a raster format, so it needs no
image library at all -- see `make_upload`'s `fmt='SVG'` case.
"""


MALFORMED_SVG_BYTES = (b'<?xml version="1.0" encoding="UTF-8"?>'
                       b'<!DOCTYPE svg [<!ENTITY xxe "pwned">]>'
                       b'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8">'
                       b'<rect width="8" height="8" fill="#0a141e"/></svg>')
"""An SVG whose internal DOCTYPE subset declares an XML entity.

`refuse_svg_entity_declarations` (`app/utils.py:5542`) scans for the literal
bytes `<!ENTITY` and raises `ValueError('SVG entity declarations are not
allowed')` before py-svg-hush ever parses the document. `sanitize_svg_bytes`
calls it first (`app/utils.py:5633` onward), so `sanitize_svg`'s `except
Exception` (`app/utils.py:5730`) catches that `ValueError`, logs it, destroys
the file via `discard_unsanitized_svg`, and returns False -- `:500`'s TRUE
arm. VERIFIED against the installed py-svg-hush/this scan directly:

    from app.utils import refuse_svg_entity_declarations
    refuse_svg_entity_declarations(MALFORMED_SVG_BYTES)
    # -> ValueError: SVG entity declarations are not allowed

`make_upload` has no `fmt` that produces this -- its own docstring says a
test wanting `:500`'s TRUE condition "needs a different, malformed payload"
-- so this is built directly as a `FileStorage`, not through that helper.
"""


class _StubS3Client:
    """A boto3 S3 client that does and records nothing, for a test that needs S3 on but does not check the upload."""

    def upload_file(self, *args, **kwargs):
        pass

    def close(self):
        pass


class _StubBoto3Session:
    """Stands in for `boto3.session.Session` and hands out a `_StubS3Client`."""

    def __call__(self):
        return self

    def client(self, **kwargs):
        return _StubS3Client()


def make_upload(filename='pic.png', fmt='PNG', size=(8, 8), colour=(10, 20, 30),
                content_type=None):
    """A `FileStorage` built in memory, so no image files are needed.

    `fmt='SVG'` gives `SVG_BYTES`, which `sanitize_svg` accepts. Any other `fmt` is encoded by Pillow, so
    `filename='pic.heic', fmt='PNG'` is PNG bytes under a .heic name: enough for a check on the name, not for a real
    HEIC or AVIF decode. `content_type` defaults to the type of `fmt`.
    """
    if fmt.upper() == 'SVG':
        buf = BytesIO(SVG_BYTES)
        return FileStorage(stream=buf, filename=filename,
                           content_type=content_type or 'image/svg+xml')
    buf = BytesIO()
    Image.new('RGB', size, colour).save(buf, format=fmt)
    buf.seek(0)
    return FileStorage(stream=buf, filename=filename,
                       content_type=content_type or f'image/{fmt.lower()}')


def test_an_uploaded_image_is_saved_and_linked(db_session, chdir_upload, http_mock):
    """Upload to linked `File` row, end to end. The HEAD route matches any url, so only the check on `source_url` shows
    that the `app/` prefix of the path on disk was removed.
    """
    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload())

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    db.session.refresh(s.post)
    assert s.post.image_id is not None
    file = db.session.get(File, s.post.image_id)
    assert '/app/' not in file.source_url
    assert '/static/media/posts/' in file.source_url


def test_a_disallowed_extension_is_refused(db_session, chdir_upload):
    """`edit_post` has its own copy of `make_post`'s extension check, so it is called directly. The empty directory
    shows the refusal came before the save: the check on the decoded format raises the same message.
    """
    s = _seed()
    with pytest.raises(Exception, match='filetype not allowed'):
        edit_post(_api_input(), s.post, POST_TYPE_ARTICLE, SRC_API, user=s.user,
                  uploaded_file=make_upload(filename='payload.exe'))

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert written == []


def test_an_allowed_extension_passes(db_session, chdir_upload, http_mock):
    """The control for the refusal above: the same call with an allowed extension writes a file."""
    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload(filename='pic.png'))

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    db.session.refresh(s.post)
    assert s.post.image_id is not None


def test_an_mpo_upload_is_stored_as_rgb(db_session, chdir_upload, http_mock):
    """Pillow saves '.mpo' as JPEG, which cannot hold an alpha channel, so it must be converted to RGB and not RGBA."""
    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/jpeg'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload(filename='photo.mpo', fmt='MPO', content_type='image/jpeg'))

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert [path.suffix for path in written] == ['.mpo']
    with Image.open(written[0]) as img:
        assert (img.format, img.mode) == ('JPEG', 'RGB')
    db.session.refresh(s.post)
    assert s.post.image_id is not None


def test_a_video_upload_is_refused_when_video_uploads_are_off(db_session, chdir_upload):
    """A video is stored only as media, by a moderator creating a post in a video channel. Here uploads are at their
    default, off.
    """
    s = _seed()
    with pytest.raises(Exception, match='filetype not allowed'):
        edit_post(_api_input(), s.post, POST_TYPE_VIDEO, SRC_API, user=s.user,
                  uploaded_file=make_upload(filename='clip.mp4'))

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert written == []


def test_a_video_file_is_refused_by_the_image_path_even_with_uploads_on(db_session, chdir_upload):
    """Turning video uploads on does not widen the image path's extension list."""
    s = _seed()
    set_setting('allow_video_file_uploads', 'yes')
    with pytest.raises(Exception, match='filetype not allowed'):
        edit_post(_api_input(), s.post, POST_TYPE_VIDEO, SRC_API, user=s.user,
                  uploaded_file=make_upload(filename='clip.mp4'))

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert written == []


def test_a_mov_upload_never_reaches_pillow(db_session, chdir_upload):
    """Refused by name before any byte is read: Pillow raises `UnidentifiedImageError` on a QuickTime container."""
    s = _seed()
    upload = FileStorage(stream=BytesIO(b'\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  '),
                         filename='clip.mov', content_type='video/quicktime')
    set_setting('allow_video_file_uploads', 'yes')
    with pytest.raises(Exception, match='filetype not allowed'):
        edit_post(_api_input(), s.post, POST_TYPE_VIDEO, SRC_API, user=s.user, uploaded_file=upload)

    assert list(chdir_upload.rglob('app/static/media/posts/*/*/*')) == []


@pytest.mark.parametrize('name', ['pic.heic', 'pic.heif'])
def test_a_genuine_heic_upload_is_accepted(db_session, chdir_upload, http_mock, name):
    """Pillow reports a .heic file as 'HEIF', which the format check must match to '.heic' too. `make_upload` cannot
    build real HEIC bytes, so pillow_heif encodes them here.
    """
    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/heic'})
    s = _seed()
    buf = BytesIO()
    pillow_heif.from_pillow(Image.new('RGB', (8, 8), (4, 5, 6))).save(buf, format='HEIF')
    buf.seek(0)
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=FileStorage(stream=buf, filename=name, content_type='image/heic'))

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1


def media_channel_seed(monkeypatch):
    """`_seed`'s post in a video channel its author moderates, with uploads open to users. `queue_probe` is recorded in
    `probes` instead of queued.
    """
    s = _seed()
    s.community.kind = COMMUNITY_KIND_VIDEO_CHANNEL
    make_community_member(s.user, s.community, is_moderator=True)
    set_setting('allow_video_file_uploads', 'users')
    probes = []
    monkeypatch.setattr(post_module, 'queue_probe', probes.append)
    s.probes = probes
    return s


def h264_upload():
    with open(os.path.join(MEDIA_FIXTURES, 'video_h264.mp4'), 'rb') as f:
        return FileStorage(stream=BytesIO(f.read()), filename='clip.mp4')


def test_a_video_upload_is_judged_against_the_api_caller(db_session, chdir_upload, monkeypatch):
    """The permission is the passed user's, not `current_user`'s, which is absent here. `edit_post` does not queue the
    probe: `make_post` does, after the create.
    """
    s = media_channel_seed(monkeypatch)
    edit_post(_api_input(), s.post, POST_TYPE_VIDEO, SRC_API, user=s.user, uploaded_file=h264_upload(),
              from_scratch=True)

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert [p.suffix for p in written] == ['.mp4']
    assert s.post.status == POST_STATUS_PROCESSING and s.probes == []


def test_an_upload_lands_in_the_per_post_media_directory(db_session, chdir_upload, http_mock):
    """Without S3 the file goes in a directory named after the first four characters of its random name. The length and
    prefix checks pin that split; the glob alone would accept any two directory names.
    """
    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload())

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    assert not list(chdir_upload.rglob('app/static/tmp'))

    leaf = written[0]
    level2, level1 = leaf.parent.name, leaf.parent.parent.name
    assert len(level1) == 2 and len(level2) == 2
    assert leaf.stem[0:2] == level1
    assert leaf.stem[2:4] == level2


def test_an_upload_lands_in_the_s3_tmp_directory(db_session, chdir_upload, http_mock, app, monkeypatch):
    """With S3 configured the file goes to `app/static/tmp`. The directory is what is checked, because the file is
    removed after the upload. boto3 is stubbed so that no network call is made.
    """
    monkeypatch.setitem(app.config, 'S3_ACCESS_KEY', 'test-key')
    monkeypatch.setitem(app.config, 'S3_ACCESS_SECRET', 'test-secret')
    monkeypatch.setitem(app.config, 'S3_ENDPOINT', 'https://s3.example.test')
    monkeypatch.setitem(app.config, 'S3_PUBLIC_URL', 'cdn.example.test')
    monkeypatch.setattr(post_module, 'boto3',
                        SimpleNamespace(session=SimpleNamespace(Session=_StubBoto3Session())))
    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()

    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload())

    assert (chdir_upload / 'app' / 'static' / 'tmp').is_dir()
    assert not list(chdir_upload.rglob('app/static/media/posts'))


def test_c2pa_flags_the_post_as_ai_generated_when_a_manifest_says_so(
        db_session, chdir_upload, http_mock, monkeypatch):
    """No image built here can carry a C2PA manifest, so `inspect_image_c2pa` is replaced. The input says
    `ai_generated=False`, so True can only come from the manifest.
    """
    def fake_inspect_image_c2pa(data, mimetype):
        return {'c2pa': {'present': True, 'ai_generated': True,
                         'creator': None, 'software': None}}

    monkeypatch.setattr(post_module, 'inspect_image_c2pa', fake_inspect_image_c2pa)
    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()

    edit_post(_api_input(ai_generated=False), s.post, POST_TYPE_IMAGE, SRC_API,
              user=s.user, uploaded_file=make_upload())

    db.session.refresh(s.post)
    assert s.post.ai_generated is True


def test_c2pa_leaves_the_post_unflagged_without_an_ai_generated_manifest(
        db_session, chdir_upload, http_mock):
    """The control for the test above, with the real `inspect_image_c2pa` reading an image that has no manifest."""
    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(ai_generated=False), s.post, POST_TYPE_IMAGE, SRC_API,
              user=s.user, uploaded_file=make_upload())

    db.session.refresh(s.post)
    assert s.post.ai_generated is False


def test_heic_extension_registers_the_heif_opener(db_session, chdir_upload, http_mock, monkeypatch):
    """PNG bytes under a .heic name: the opener is chosen by the filename. The spy wraps the real
    `register_heif_opener`, which the save to a .heic path needs. A successful upload would prove nothing, because the
    registration lasts for the whole process and an earlier test may have made it.

    The control for the empty SVG call list is `test_svg_extension_is_sanitized_successfully`, which uses the same spy.
    """
    heif_spy_calls = []
    real_register_heif_opener = post_module.register_heif_opener

    def heif_spy():
        heif_spy_calls.append(True)
        return real_register_heif_opener()

    svg_spy_calls = []
    monkeypatch.setattr(post_module, 'register_heif_opener', heif_spy)
    monkeypatch.setattr(post_module, 'sanitize_svg',
                        lambda path: (svg_spy_calls.append(path), True)[1])

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload(filename='pic.heic', fmt='PNG'))

    assert heif_spy_calls == [True]
    assert svg_spy_calls == []
    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1


def test_svg_extension_is_sanitized_successfully(db_session, chdir_upload, http_mock, monkeypatch):
    """Also the control for the SVG spy in the HEIC test above. Pillow never opens an SVG, so the stored file is the
    sanitizer's output.
    """
    svg_spy_calls = []
    real_sanitize_svg = post_module.sanitize_svg

    def svg_spy(path):
        svg_spy_calls.append(path)
        return real_sanitize_svg(path)

    monkeypatch.setattr(post_module, 'sanitize_svg', svg_spy)

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload(filename='pic.svg', fmt='SVG'))

    assert svg_spy_calls != []
    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    db.session.refresh(s.post)
    assert s.post.image_id is not None


def test_a_gif_path_skips_the_pil_reencode_block(db_session, chdir_upload, http_mock, monkeypatch):
    """Re-encoding would lose a GIF's animation. The spy on `Image.open` is the only proof the block was skipped: a GIF
    that entered it would also be stored and linked. The JPEG test below is the control for the spy.
    """
    open_calls = []
    real_open = Image.open

    def spy_open(*a, **kw):
        open_calls.append(a)
        return real_open(*a, **kw)

    monkeypatch.setattr(post_module.Image, 'open', spy_open)

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/gif'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload(filename='pic.gif', fmt='GIF'))

    assert open_calls == []
    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    db.session.refresh(s.post)
    assert s.post.image_id is not None


def test_a_file_whose_bytes_disagree_with_its_name_is_refused(db_session, chdir_upload, monkeypatch):
    """The name passes the extension check, and the decoded format is refused. BMP, because Pillow can write it and no
    extension list names it. The `Image.open` spy shows it was this refusal and not the one by name, which has the same
    message.
    """
    s = _seed()
    opened = []
    real_open = Image.open

    def spy_open(fp, *args, **kwargs):
        opened.append(fp)
        return real_open(fp, *args, **kwargs)

    monkeypatch.setattr(post_module.Image, 'open', spy_open)
    with pytest.raises(Exception, match='filetype not allowed'):
        edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
                  uploaded_file=make_upload(filename='pic.png', fmt='BMP'))

    assert len(opened) == 1
    assert list(chdir_upload.rglob('app/static/media/posts/*/*/*')) == []


@pytest.mark.parametrize('content', [b'not an image at all', None], ids=['garbage', 'truncated_png'])
def test_a_file_pillow_cannot_decode_is_refused_and_not_left_behind(db_session, chdir_upload, content):
    """The message must not be Pillow's, which can name the file's path on this server, and the saved bytes must be
    removed.
    """
    if content is None:
        buffer = BytesIO()
        Image.new('RGB', (64, 64)).save(buffer, format='PNG', compress_level=0)
        content = buffer.getvalue()[:6000]
    s = _seed()
    with pytest.raises(Exception) as caught:
        edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
                  uploaded_file=FileStorage(stream=BytesIO(content), filename='pic.png', content_type='image/png'))
    assert str(caught.value) == 'filetype not allowed'
    assert list(chdir_upload.rglob('app/static/media/posts/*/*/*')) == []


def test_an_image_over_the_size_cap_is_refused_and_not_stored(db_session, chdir_upload):
    s = _seed()
    with pytest.raises(Exception, match='image is too large'):
        edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
                  uploaded_file=FileStorage(stream=BytesIO(b'x' * (MAX_IMAGE_UPLOAD_BYTES + 1)), filename='pic.png',
                                            content_type='image/png'))
    assert list(chdir_upload.rglob('app/static/media/posts/*/*/*')) == []


@pytest.mark.parametrize('size', [(7072, 7072), (10000, 10000)], ids=['just_over_the_cap', 'pillow_warning_band'])
def test_an_image_over_the_pixel_cap_is_refused_and_not_left_behind(db_session, chdir_upload, size):
    """A file of a few KB can declare a huge image. It is refused from the header, before it is decoded."""
    assert size[0] * size[1] > IMAGE_PIXEL_CAP
    buffer = BytesIO()
    Image.new('1', size).save(buffer, format='PNG')
    s = _seed()
    with pytest.raises(Exception) as caught:
        edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
                  uploaded_file=FileStorage(stream=BytesIO(buffer.getvalue()), filename='pic.png',
                                            content_type='image/png'))
    assert str(caught.value) == 'filetype not allowed'
    assert list(chdir_upload.rglob('app/static/media/posts/*/*/*')) == []


def test_a_jpeg_upload_takes_the_to_srgb_conversion_path(db_session, chdir_upload, http_mock, monkeypatch):
    """Also the control for the two tests that assert an empty call list: the GIF test's `Image.open` spy and the RGBA
    test's `to_srgb` spy.
    """
    calls = []
    real_to_srgb = post_module.to_srgb

    def spy_to_srgb(img, *a, **kw):
        calls.append(True)
        return real_to_srgb(img, *a, **kw)

    monkeypatch.setattr(post_module, 'to_srgb', spy_to_srgb)

    open_calls = []
    real_open = Image.open

    def spy_open(*a, **kw):
        open_calls.append(a)
        return real_open(*a, **kw)

    monkeypatch.setattr(post_module.Image, 'open', spy_open)

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/jpeg'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload(filename='pic.jpg', fmt='JPEG'))

    assert calls == [True]
    assert len(open_calls) == 1
    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    db.session.refresh(s.post)
    assert s.post.image_id is not None


def test_a_non_jpeg_upload_takes_the_rgba_conversion_path(db_session, chdir_upload, http_mock, app, monkeypatch):
    """Either conversion would store a file, so the test checks that `to_srgb` was not called and that the saved image
    is RGBA.
    """
    assert app.config['MEDIA_IMAGE_FORMAT'] == ''

    calls = []
    monkeypatch.setattr(post_module, 'to_srgb', lambda *a, **kw: calls.append(True))

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload(filename='pic.png', fmt='PNG'))

    assert calls == []
    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    db.session.refresh(s.post)
    assert s.post.image_id is not None
    with Image.open(written[0]) as saved:
        assert saved.mode == 'RGBA'


def test_the_configured_max_dimension_actually_shrinks_the_thumbnail(
        db_session, chdir_upload, http_mock, app, monkeypatch):
    """The other uploads here are smaller than the default limit, so only a limit below the image's size shows that the
    setting is read.
    """
    assert app.config['MEDIA_IMAGE_FORMAT'] == ''
    monkeypatch.setitem(app.config, 'MEDIA_IMAGE_MAX_DIMENSION', 4)

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload(filename='pic.png', fmt='PNG', size=(8, 8)))

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    with Image.open(written[0]) as saved:
        assert saved.size == (4, 4)


def test_exif_orientation_is_corrected_before_conversion(
        db_session, chdir_upload, http_mock, app):
    """A non-square JPEG with an orientation tag: the stored size is swapped only if the rotation was applied. The
    default maximum dimension is asserted because a smaller one would resize the image too.
    """
    assert app.config['MEDIA_IMAGE_MAX_DIMENSION'] == 2000

    buf = BytesIO()
    img = Image.new('RGB', (8, 4), (10, 20, 30))
    exif = img.getexif()
    exif[0x0112] = 6  # needs a 270-degree rotation to display upright
    img.save(buf, format='JPEG', exif=exif)
    buf.seek(0)
    uploaded_file = FileStorage(stream=buf, filename='pic.jpg', content_type='image/jpeg')

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/jpeg'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=uploaded_file)

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    with Image.open(written[0]) as saved:
        assert saved.size == (4, 8)


@pytest.mark.parametrize('content', [jpeg_with_gps_exif()] + [jpeg_with_malformed_exif(n) for n in MALFORMED_EXIF],
                         ids=['gps_exif_and_xmp', *MALFORMED_EXIF])
def test_an_avif_carries_no_uploader_metadata(db_session, chdir_upload, http_mock, app, monkeypatch, content):
    """Pillow's AVIF writer copies EXIF and XMP, GPS position included, from the image it is given, and a malformed EXIF
    block can break the save. Named '.png' to take the `convert('RGBA')` path: `to_srgb`, used for '.jpg', builds a new
    image without the metadata.
    """
    monkeypatch.setitem(app.config, 'MEDIA_IMAGE_FORMAT', 'AVIF')
    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/avif'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=FileStorage(stream=BytesIO(content), filename='pic.png', content_type='image/png'))

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert [path.suffix for path in written] == ['.avif']
    assert_no_metadata(written[0], 'AVIF')


def test_a_malformed_svg_fails_sanitization_and_is_rejected(db_session, chdir_upload):
    """`sanitize_svg` destroys a file it cannot clean, so nothing may be left on disk."""
    upload = FileStorage(stream=BytesIO(MALFORMED_SVG_BYTES), filename='evil.svg',
                         content_type='image/svg+xml')
    s = _seed()
    with pytest.raises(Exception, match='SVG file could not be sanitized'):
        edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
                  uploaded_file=upload)

    assert not list(chdir_upload.rglob('app/static/media/posts/*/*/*'))


def test_a_configured_format_rewrites_the_saved_extension(
        db_session, chdir_upload, http_mock, app, monkeypatch):
    """The stored extension follows the configured format, and the original upload is removed once it is re-encoded."""
    monkeypatch.setitem(app.config, 'MEDIA_IMAGE_FORMAT', 'WEBP')
    assert app.config['MEDIA_IMAGE_FORMAT'] == 'WEBP'

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload(filename='pic.png', fmt='PNG'))

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    assert written[0].suffix == '.webp'
    db.session.refresh(s.post)
    assert s.post.image_id is not None


def test_default_media_image_quality_passes_the_quality_kwarg(
        db_session, chdir_upload, http_mock, app, monkeypatch):
    """`Image.Image.save` is patched on the class because `edit_post` saves a converted copy, not the object
    `Image.open` returned. `make_upload` saves through it too, so calls are filtered to those with `optimize`. Also the
    control for the test below.
    """
    assert app.config['MEDIA_IMAGE_QUALITY'] == 90
    assert app.config['MEDIA_IMAGE_FORMAT'] == ''

    save_calls = []
    real_save = Image.Image.save

    def spy_save(self, *a, **kw):
        save_calls.append(kw)
        return real_save(self, *a, **kw)

    monkeypatch.setattr(Image.Image, 'save', spy_save)

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload(filename='pic.png', fmt='PNG'))

    reencode_calls = [kw for kw in save_calls if 'optimize' in kw]
    assert len(reencode_calls) == 1
    assert reencode_calls[0].get('quality') == 90
    assert reencode_calls[0].get('optimize') is True

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    db.session.refresh(s.post)
    assert s.post.image_id is not None


def test_falsy_media_image_quality_omits_the_quality_kwarg(
        db_session, chdir_upload, http_mock, app, monkeypatch):
    """Quality 0 leaves the choice to Pillow. The same spy as in the test above."""
    monkeypatch.setitem(app.config, 'MEDIA_IMAGE_QUALITY', 0)
    assert app.config['MEDIA_IMAGE_QUALITY'] == 0
    assert app.config['MEDIA_IMAGE_FORMAT'] == ''

    save_calls = []
    real_save = Image.Image.save

    def spy_save(self, *a, **kw):
        save_calls.append(kw)
        return real_save(self, *a, **kw)

    monkeypatch.setattr(Image.Image, 'save', spy_save)

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload(filename='pic.png', fmt='PNG'))

    reencode_calls = [kw for kw in save_calls if 'optimize' in kw]
    assert len(reencode_calls) == 1
    assert 'quality' not in reencode_calls[0]

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    db.session.refresh(s.post)
    assert s.post.image_id is not None


def test_image_hashing_endpoint_disabled_by_default_skips_hash_retrieval(
        db_session, chdir_upload, http_mock, app, monkeypatch):
    """The control for the empty call list is
    `test_image_hashing_retrieves_a_hash_for_a_configured_endpoint_and_non_video_upload`.
    """
    assert app.config['IMAGE_HASHING_ENDPOINT'] == ''

    hash_calls = []
    monkeypatch.setattr(post_module, 'retrieve_image_hash',
                        lambda url: hash_calls.append(url))

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload())

    assert hash_calls == []
    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    db.session.refresh(s.post)
    assert s.post.image_id is not None


def test_a_video_upload_skips_image_hashing_even_when_the_endpoint_is_configured(
        db_session, chdir_upload, app, monkeypatch):
    """A media upload does not go through the image path, so it is never sent to the hashing endpoint. The control is
    the test below.
    """
    monkeypatch.setitem(app.config, 'IMAGE_HASHING_ENDPOINT', 'https://hash.example.test')
    hash_calls = []
    monkeypatch.setattr(post_module, 'retrieve_image_hash', lambda url: hash_calls.append(url))
    s = media_channel_seed(monkeypatch)
    edit_post(_api_input(), s.post, POST_TYPE_VIDEO, SRC_API, user=s.user, uploaded_file=h264_upload(),
              from_scratch=True)

    assert hash_calls == []
    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1


def test_image_hashing_retrieves_a_hash_for_a_configured_endpoint_and_non_video_upload(
        db_session, chdir_upload, http_mock, app, monkeypatch):
    """`retrieve_image_hash` returns None, so the blocklist must not be asked. The url is checked too, because a call
    count alone would accept an empty one.
    """
    monkeypatch.setitem(app.config, 'IMAGE_HASHING_ENDPOINT', 'https://hash.example.test')

    hash_calls = []
    monkeypatch.setattr(post_module, 'retrieve_image_hash',
                        lambda url: hash_calls.append(url) or None)

    blocked_calls = []
    monkeypatch.setattr(post_module, 'hash_matches_blocked_image',
                        lambda hash: blocked_calls.append(hash) or False)

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload())

    assert len(hash_calls) == 1
    assert hash_calls[0] != ''
    assert '/static/media/posts/' in hash_calls[0]
    assert blocked_calls == []
    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1
    db.session.refresh(s.post)
    assert s.post.image_id is not None


def test_a_blocked_image_hash_raises_and_rejects_the_post(
        db_session, chdir_upload, app, monkeypatch):
    """The hash and the match are faked. The refusal comes after the save, so the file is still on disk."""
    monkeypatch.setitem(app.config, 'IMAGE_HASHING_ENDPOINT', 'https://hash.example.test')
    monkeypatch.setattr(post_module, 'retrieve_image_hash', lambda url: '1' * 256)

    blocked_calls = []

    def fake_hash_matches_blocked_image(hash):
        blocked_calls.append(hash)
        return True

    monkeypatch.setattr(post_module, 'hash_matches_blocked_image', fake_hash_matches_blocked_image)

    s = _seed()
    with pytest.raises(Exception, match='This image is blocked'):
        edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
                  uploaded_file=make_upload())

    assert blocked_calls == ['1' * 256]
    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1


def test_the_local_file_survives_when_s3_is_not_configured(db_session, chdir_upload, http_mock, app):
    """The control for `test_an_s3_upload_removes_the_local_file` below."""
    assert app.config['S3_ACCESS_KEY'] == ''
    assert app.config['S3_ACCESS_SECRET'] == ''
    assert app.config['S3_ENDPOINT'] == ''

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload())

    written = list(chdir_upload.rglob('app/static/media/posts/*/*/*'))
    assert len(written) == 1


def test_an_s3_upload_removes_the_local_file(db_session, chdir_upload, http_mock, app, monkeypatch):
    """The local copy must go once it is on S3. The `os.unlink` spy lists `app/static/tmp` just before the removal,
    which shows the later empty listing is not a glob that never matches. The stored url is checked for https, which the
    HEAD route does not check.
    """
    session = _RecordingBoto3Session()
    monkeypatch.setattr(post_module, 'boto3',
                        SimpleNamespace(session=SimpleNamespace(Session=session)))
    monkeypatch.setitem(app.config, 'S3_ACCESS_KEY', 'test-key')
    monkeypatch.setitem(app.config, 'S3_ACCESS_SECRET', 'test-secret')
    monkeypatch.setitem(app.config, 'S3_ENDPOINT', 'https://s3.example.test')
    monkeypatch.setitem(app.config, 'S3_PUBLIC_URL', 'cdn.example.test')

    pre_unlink_snapshots = []
    real_unlink = post_module.os.unlink

    def unlink_spy(path):
        pre_unlink_snapshots.append(list(chdir_upload.rglob('app/static/tmp/*')))
        real_unlink(path)

    monkeypatch.setattr(post_module.os, 'unlink', unlink_spy)

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload())

    calls = session.client_instance.upload_file_calls
    assert len(calls) == 1
    local_path = calls[0][0][0]
    assert not (chdir_upload / local_path).exists()
    assert len(pre_unlink_snapshots) == 1
    assert len(pre_unlink_snapshots[0]) == 1
    assert list(chdir_upload.rglob('app/static/tmp/*')) == []
    assert session.client_instance.close_calls == 1

    db.session.refresh(s.post)
    file = db.session.get(File, s.post.image_id)
    assert file.source_url.startswith('https://cdn.example.test/posts/')


def test_extra_args_include_storage_class_and_public_acl_when_configured(
        db_session, chdir_upload, http_mock, app, monkeypatch):
    """The arguments recorded by the S3 client are the only place these two settings show."""
    session = _RecordingBoto3Session()
    monkeypatch.setattr(post_module, 'boto3',
                        SimpleNamespace(session=SimpleNamespace(Session=session)))
    monkeypatch.setitem(app.config, 'S3_ACCESS_KEY', 'test-key')
    monkeypatch.setitem(app.config, 'S3_ACCESS_SECRET', 'test-secret')
    monkeypatch.setitem(app.config, 'S3_ENDPOINT', 'https://s3.example.test')
    monkeypatch.setitem(app.config, 'S3_PUBLIC_URL', 'cdn.example.test')
    monkeypatch.setitem(app.config, 'S3_STORAGE_CLASS', 'GLACIER')
    monkeypatch.setitem(app.config, 'S3_PUBLIC_ACL', True)

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload())

    calls = session.client_instance.upload_file_calls
    assert len(calls) == 1
    extra_args = calls[0][1]['ExtraArgs']
    assert extra_args['StorageClass'] == 'GLACIER'
    assert extra_args['ACL'] == 'public-read'


def test_extra_args_omit_storage_class_and_public_acl_by_default(
        db_session, chdir_upload, http_mock, app, monkeypatch):
    """The defaults are asserted because the test depends on them. `ContentType` is always sent."""
    assert app.config['S3_STORAGE_CLASS'] == ''
    assert app.config['S3_PUBLIC_ACL'] is False

    session = _RecordingBoto3Session()
    monkeypatch.setattr(post_module, 'boto3',
                        SimpleNamespace(session=SimpleNamespace(Session=session)))
    monkeypatch.setitem(app.config, 'S3_ACCESS_KEY', 'test-key')
    monkeypatch.setitem(app.config, 'S3_ACCESS_SECRET', 'test-secret')
    monkeypatch.setitem(app.config, 'S3_ENDPOINT', 'https://s3.example.test')
    monkeypatch.setitem(app.config, 'S3_PUBLIC_URL', 'cdn.example.test')

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload())

    calls = session.client_instance.upload_file_calls
    assert len(calls) == 1
    extra_args = calls[0][1]['ExtraArgs']
    assert 'StorageClass' not in extra_args
    assert 'ACL' not in extra_args
    assert extra_args['ContentType'] == 'image/png'


def test_extra_args_distinguish_storage_class_from_public_acl_when_only_one_is_set(
        db_session, chdir_upload, http_mock, app, monkeypatch):
    """The two tests above turn both settings on or both off, so they would miss a mix-up between them. Only one is set
    here.
    """
    assert app.config['S3_PUBLIC_ACL'] is False

    session = _RecordingBoto3Session()
    monkeypatch.setattr(post_module, 'boto3',
                        SimpleNamespace(session=SimpleNamespace(Session=session)))
    monkeypatch.setitem(app.config, 'S3_ACCESS_KEY', 'test-key')
    monkeypatch.setitem(app.config, 'S3_ACCESS_SECRET', 'test-secret')
    monkeypatch.setitem(app.config, 'S3_ENDPOINT', 'https://s3.example.test')
    monkeypatch.setitem(app.config, 'S3_PUBLIC_URL', 'cdn.example.test')
    monkeypatch.setitem(app.config, 'S3_STORAGE_CLASS', 'GLACIER')

    http_mock.head(url__regex=r'.*').respond(200, headers={'Content-Type': 'image/png'})
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_IMAGE, SRC_API, user=s.user,
              uploaded_file=make_upload())

    calls = session.client_instance.upload_file_calls
    assert len(calls) == 1
    extra_args = calls[0][1]['ExtraArgs']
    assert extra_args['StorageClass'] == 'GLACIER'
    assert 'ACL' not in extra_args
