"""How `url_to_thumbnail_file` reads the Content-Type a peer sends with an image, and what it stores or uploads as a
result; and `discard_unsanitized_svg`.

Media types are case-insensitive (RFC 9110 section 8.3.1). The type decides whether the image is accepted, which
extension it gets and whether it is sanitised as an SVG. tests/test_utils_security.py covers the extension allowlist and
tests/test_utils_thumbnail_s3.py the object storage keys.
"""
import io
import os
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from flask import current_app
from PIL import Image as PILImage

from app.utils import url_to_thumbnail_file
from app.svg_guard import discard_unsanitized_svg
from app.capped_fetch import FETCH_MAX_BYTES, MEDIA_MAX_BYTES

pytestmark = pytest.mark.usefixtures('private_static_tree')

MEDIA_ROOT = 'app/static'

CLEAN_SVG = (b'<svg xmlns="http://www.w3.org/2000/svg">'
             b'<script>alert(1)</script><rect width="1" height="1"/></svg>')


def a_png(size=(400, 300)):
    """A real PNG: Pillow reads the content, whatever the header says."""
    buffer = io.BytesIO()
    PILImage.new('RGB', size, (10, 120, 200)).save(buffer, format='PNG')
    return buffer.getvalue()


def files_under(root):
    found = []
    for directory, _subdirectories, names in os.walk(root):
        found.extend(os.path.join(directory, name) for name in names)
    return sorted(found)


@pytest.fixture
def fetch(app, http_mock):
    """Fetch one thumbnail. Everything it wrote under the static tree is removed afterwards."""
    written = []

    def run(content, content_type, url=None):
        url = url or f'https://thumbnails.example/{len(written)}-probe'
        http_mock.get(url).mock(return_value=httpx.Response(
            200, content=content, headers={'content-type': content_type}))
        before = files_under(MEDIA_ROOT)
        result = url_to_thumbnail_file(url)
        written.extend(sorted(set(files_under(MEDIA_ROOT)) - set(before)))
        return result

    yield run
    for path in written:
        if os.path.isfile(path):
            os.unlink(path)


@pytest.fixture
def keeps_the_fetched_extension(monkeypatch):
    """Turn the resize's reformat off, so the stored name shows the extension the header was read as. With
    `MEDIA_IMAGE_MEDIUM_FORMAT` set, the resize renames the file to the configured format.
    """
    monkeypatch.setitem(current_app.config, 'MEDIA_IMAGE_MEDIUM_FORMAT', '')


class TestTheContentTypeIsReadCaseInsensitively:
    """A peer may send any of these spellings."""

    def test_an_uppercase_media_type_is_still_an_image(self, fetch):
        assert fetch(a_png(), 'IMAGE/PNG') is not None

    def test_a_mixed_case_media_type_is_too(self, fetch):
        assert fetch(a_png(), 'Image/Png') is not None

    def test_an_uppercase_subtype_still_picks_the_right_extension(
            self, fetch, keeps_the_fetched_extension):
        """The allowlist of extensions is lower case, so an unfolded `.PNG` would become `.img`, which Pillow cannot
        save.
        """
        stored = fetch(a_png(), 'IMAGE/PNG')

        assert stored.file_path.endswith('_512.png')

    def test_an_uppercase_jpeg_still_maps_to_jpg(self, fetch, keeps_the_fetched_extension):
        stored = fetch(a_png(), 'IMAGE/JPEG')

        assert stored.file_path.endswith('_512.jpg')

    def test_the_bytes_are_written_under_an_allowlisted_extension(self, fetch):
        """The resize renames the file afterwards, so the name the peer's bytes were written under shows only in what
        `Image.open` was given.
        """
        opened = []
        real_open = PILImage.open

        def record(path, *args, **kwargs):
            opened.append(path)
            return real_open(path, *args, **kwargs)

        with patch('app.utils.Image.open', side_effect=record):
            assert fetch(a_png(), 'image/bogus') is not None

        assert opened[0].endswith('.img')
        assert not opened[0].endswith('.bogus')

    def test_a_content_type_that_is_not_an_image_is_still_refused(self, fetch):
        """The control: ignoring case must not widen what is accepted."""
        assert fetch(b'<html><script>alert(1)</script></html>', 'TEXT/HTML') is None

    def test_an_image_over_the_default_cap_is_kept(self, fetch):
        """A thumbnail may be larger than `get_request`'s default cap. Pillow ignores the bytes after the PNG's end."""
        assert fetch(a_png() + b'\0' * FETCH_MAX_BYTES, 'image/png') is not None

    def test_an_image_over_the_cap_is_refused(self, fetch):
        """The response is cut off, not buffered whole and stored."""
        assert fetch(a_png() + b'\0' * MEDIA_MAX_BYTES, 'image/png') is None

    def test_a_response_with_no_content_type_is_refused(self, fetch):
        url = 'https://thumbnails.example/headerless'
        # respx cannot easily send a response with no content type, so the fetch itself is patched.
        with patch('app.utils._capped_get', return_value=SimpleNamespace(
                status_code=200, headers={}, content=a_png(), close=lambda: None)):
            assert url_to_thumbnail_file(url) is None


class TestTheParametersAfterTheMediaType:
    """A Content-Type header with parameters after the type, such as a charset."""

    def test_a_charset_parameter_is_stripped_before_the_subtype_is_read(
            self, fetch, keeps_the_fetched_extension):
        """Otherwise the subtype would be `png; charset=utf-8`, which is not in the allowlist."""
        stored = fetch(a_png(), 'image/png; charset=utf-8')

        assert stored is not None
        assert stored.file_path.endswith('_512.png')

    def test_the_parameter_is_stripped_whatever_its_case(self, fetch,
                                                        keeps_the_fetched_extension):
        stored = fetch(a_png(), 'IMAGE/PNG; CHARSET=UTF-8')

        assert stored.file_path.endswith('_512.png')

    def test_a_header_with_no_parameter_is_unchanged(self, fetch,
                                                    keeps_the_fetched_extension):
        stored = fetch(a_png(), 'image/png')

        assert stored.file_path.endswith('_512.png')


class TestEverySvgIsSanitisedExactlyOnce:
    """Any spelling that produces a `.svg` file must have reached the sanitiser."""

    @pytest.mark.parametrize('content_type', ['image/svg+xml', 'image/SVG+XML',
                                              'IMAGE/SVG+XML', 'image/SVG',
                                              'image/svg+xml; charset=utf-8'])
    def test_the_script_is_removed_whatever_the_header_spelling_is(self, fetch,
                                                                  content_type):
        stored = fetch(CLEAN_SVG, content_type)

        assert stored is not None
        assert stored.thumbnail_path.endswith('.svg')
        with open(stored.thumbnail_path, 'rb') as handle:
            content = handle.read()
        assert b'script' not in content.lower()
        assert b'<rect' in content

    def test_an_svg_that_cannot_be_sanitised_is_dropped_whatever_the_spelling(self, fetch):
        """Storing a row would mean serving the peer's bytes as they came."""
        entity_svg = (b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY x "y">]>'
                      b'<svg xmlns="http://www.w3.org/2000/svg">&x;</svg>')

        assert fetch(entity_svg, 'IMAGE/SVG+XML') is None

    def test_an_svg_is_not_resized(self, fetch):
        """An SVG has no pixel size, so the one sanitised file is used for both sizes."""
        stored = fetch(CLEAN_SVG, 'image/SVG+XML')

        assert stored.thumbnail_width is None
        assert stored.width is None
        assert stored.file_path == stored.thumbnail_path

    def test_an_ordinary_image_is_not_sanitised(self, fetch):
        """The control: the sanitiser raises on a PNG, so sending one there would drop it."""
        calls = []

        with patch('app.utils.sanitize_svg_bytes',
                   side_effect=lambda data: calls.append(data) or data):
            assert fetch(a_png(), 'image/png') is not None

        assert calls == []


class TestTheConfiguredMediumFormat:
    """The format a medium-sized copy is saved in, set in the environment or by default."""

    def test_avif_is_registered_with_pillow_before_the_save(self, fetch, monkeypatch):
        """Pillow writes AVIF itself, with no plugin, so this checks that the installed version can."""
        monkeypatch.setitem(current_app.config, 'MEDIA_IMAGE_MEDIUM_FORMAT', 'AVIF')

        stored = fetch(a_png(), 'image/png')

        assert stored is not None
        assert stored.file_path.endswith('_512.avif')
        with PILImage.open(stored.file_path) as image:
            assert image.format == 'AVIF'

    def test_the_default_format_is_webp(self, fetch):
        """The control for the configured format."""
        stored = fetch(a_png(), 'image/png')

        assert stored.file_path.endswith('_512.webp')


class _Recorder:
    """Stands in for the boto3 client and records what each upload asked for."""

    def __init__(self):
        self.uploads = []

    def upload_file(self, local, bucket, key, ExtraArgs=None):
        self.uploads.append(SimpleNamespace(local=local, bucket=bucket, key=key,
                                           extra=ExtraArgs))


@pytest.fixture
def s3(app, monkeypatch):
    """Object storage switched on, with a recording client. It checks the `ExtraArgs`, which moto does not report back
    for every storage class; tests/test_utils_thumbnail_s3.py uses moto for keys and URLs.
    """
    for key, value in (('S3_ACCESS_KEY', 'a key'),
                       ('S3_ACCESS_SECRET', 'a secret'),
                       ('S3_ENDPOINT', 'https://s3.example'),
                       ('S3_REGION', 'us-east-1'),
                       ('S3_BUCKET', 'a-bucket'),
                       ('S3_PUBLIC_URL', 'cdn.example')):
        monkeypatch.setitem(current_app.config, key, value)
    monkeypatch.setitem(current_app.config, 'S3_STORAGE_CLASS', '')
    monkeypatch.setitem(current_app.config, 'S3_PUBLIC_ACL', False)
    recorder = _Recorder()
    session = SimpleNamespace(client=lambda **kwargs: recorder)
    with patch('app.utils.boto3.session.Session', lambda: session):
        yield recorder


class TestWhatTheUploadAsksFor:
    """The arguments of the uploads to S3."""

    @pytest.fixture(autouse=True)
    def clean_tmp(self):
        """Uploads go through `app/static/tmp`. Remove what a failing test leaves there."""
        before = files_under('app/static/tmp')
        yield
        for path in sorted(set(files_under('app/static/tmp')) - set(before)):
            os.unlink(path)

    def test_no_storage_class_is_sent_by_default(self, fetch, s3):
        """Providers reject an empty `StorageClass`, so it must be left out."""
        assert fetch(a_png(), 'image/png') is not None
        assert s3.uploads != []
        for upload in s3.uploads:
            assert 'StorageClass' not in upload.extra

    def test_a_configured_storage_class_is_sent_on_every_upload(self, fetch, s3,
                                                               monkeypatch):
        """Both sizes are uploaded."""
        monkeypatch.setitem(current_app.config, 'S3_STORAGE_CLASS', 'GLACIER_IR')

        fetch(a_png(), 'image/png')

        assert len(s3.uploads) == 2
        for upload in s3.uploads:
            assert upload.extra['StorageClass'] == 'GLACIER_IR'

    def test_the_content_type_sent_is_the_one_guessed_from_the_written_file(self, fetch, s3):
        """The object is served with this type, so the peer must not choose it."""
        fetch(a_png(), 'IMAGE/PNG')

        assert s3.uploads[0].extra['ContentType'] == 'image/webp'

    def test_no_acl_is_sent_by_default(self, fetch, s3):
        """`ACL: public-read` makes the object world-readable."""
        fetch(a_png(), 'image/png')

        for upload in s3.uploads:
            assert 'ACL' not in upload.extra

    def test_a_public_acl_is_sent_when_it_is_configured(self, fetch, s3, monkeypatch):
        monkeypatch.setitem(current_app.config, 'S3_PUBLIC_ACL', True)

        fetch(a_png(), 'image/png')

        assert s3.uploads[0].extra['ACL'] == 'public-read'


class TestDiscardingAnUnsanitizableSvg:
    """It is called when an SVG already written under `app/static` cannot be sanitised. It empties the file before
    unlinking it, because that is what destroys the payload.
    """

    def test_the_file_is_removed(self, app, tmp_path):
        path = tmp_path / 'bad.svg'
        path.write_bytes(b'<svg onload="alert(1)"></svg>')

        discard_unsanitized_svg(str(path))

        assert not os.path.exists(path)

    def test_a_missing_path_is_not_created(self, app, tmp_path):
        """Opening the path for writing would create the file."""
        path = tmp_path / 'not-here.svg'

        discard_unsanitized_svg(str(path))

        assert not os.path.exists(path)

    def test_a_missing_path_is_not_an_error(self, app, tmp_path):
        """In a missing directory, a call without the check would log an error for a failure that did not happen. The
        test above cannot see that, because the file would be created and then removed.
        """
        path = tmp_path / 'gone' / 'bad.svg'
        logged = []

        with patch.object(current_app.logger, 'error',
                          side_effect=lambda message, *a, **k: logged.append(message)):
            discard_unsanitized_svg(str(path))

        assert logged == []
        assert not path.exists()

    def test_a_directory_is_left_alone(self, app, tmp_path):
        directory = tmp_path / 'adir'
        directory.mkdir()
        (directory / 'keep.txt').write_bytes(b'kept')
        logged = []

        with patch.object(current_app.logger, 'error',
                          side_effect=lambda message, *a, **k: logged.append(message)):
            discard_unsanitized_svg(str(directory))

        assert (directory / 'keep.txt').read_bytes() == b'kept'
        assert logged == []

    def test_a_file_that_cannot_be_unlinked_is_logged_rather_than_raised(self, app,
                                                                        tmp_path):
        """This runs while an upload is being refused, so raising would replace a handled refusal with a crash."""
        path = tmp_path / 'bad.svg'
        path.write_bytes(b'<svg onload="alert(1)"></svg>')
        logged = []

        with patch('app.utils.os.remove', side_effect=OSError('read-only file system')), \
                patch.object(current_app.logger, 'error',
                             side_effect=lambda message, *a, **k: logged.append(message)):
            discard_unsanitized_svg(str(path))

        assert logged != []
        assert 'read-only file system' in logged[0]
        # The payload is gone even though the file is not.
        assert path.read_bytes() == b''
