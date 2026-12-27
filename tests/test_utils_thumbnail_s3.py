"""`url_to_thumbnail_file` in app/utils.py when files are kept in S3: the images are made in app/static/tmp/, uploaded
and removed, and the row keeps public URLs. tests/test_utils_security.py covers the local disk.

moto stands in for S3 (the `bucket` fixture). `s3_key_from_url` must be able to name again the keys written here, or
the files could not be deleted later.
"""
import os

import boto3
import httpx
import pytest
from flask import current_app
from moto import mock_aws

from app.media_paths import s3_key_from_url
from app.utils import url_to_thumbnail_file

pytestmark = pytest.mark.usefixtures('private_static_tree')

URL = 'https://thumbnails.example/remote.png'
TMP_ROOT = 'app/static/tmp'


def a_png(size=(600, 400)):
    """A real PNG, since Pillow reads the content and not the extension."""
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new('RGB', size, (10, 120, 200)).save(buffer, format='PNG')
    return buffer.getvalue()


def files_under(root):
    found = []
    for directory, _subdirectories, names in os.walk(root):
        found.extend(os.path.join(directory, name) for name in names)
    return sorted(found)


@pytest.fixture
def bucket(app, monkeypatch):
    """A bucket held by moto, with the settings that turn S3 storage on. The endpoint must be a real AWS one: moto
    matches the URL, and would let a made-up host be dialled until it timed out.
    """
    monkeypatch.setitem(current_app.config, 'S3_ACCESS_KEY', 'key')
    monkeypatch.setitem(current_app.config, 'S3_ACCESS_SECRET', 'secret')
    monkeypatch.setitem(current_app.config, 'S3_ENDPOINT',
                        'https://s3.us-east-1.amazonaws.com')
    monkeypatch.setitem(current_app.config, 'S3_REGION', 'us-east-1')
    monkeypatch.setitem(current_app.config, 'S3_BUCKET', 'pyfedi-test')
    monkeypatch.setitem(current_app.config, 'S3_PUBLIC_URL', 'cdn.example')
    with mock_aws():
        client = boto3.client('s3', region_name='us-east-1')
        client.create_bucket(Bucket='pyfedi-test')
        yield client


def keys_in(client):
    listing = client.list_objects_v2(Bucket='pyfedi-test')
    return sorted(item['Key'] for item in listing.get('Contents', []))


class TestAThumbnailIsMarkedAsOurs:
    """`thumbnail_written_by_us` and `file_written_by_us` are set by the code that writes the files, in both kinds of
    storage.
    """

    def test_on_the_local_disk(self, app, http_mock):
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=a_png(), headers={'content-type': 'image/png'}))

        file = url_to_thumbnail_file(URL)

        assert file.thumbnail_path.startswith('app/static/') and file.thumbnail_written_by_us is True
        assert file.file_written_by_us is True

    def test_in_the_bucket(self, app, http_mock, bucket):
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=a_png(), headers={'content-type': 'image/png'}))

        file = url_to_thumbnail_file(URL)
        assert file.thumbnail_written_by_us is True and file.file_written_by_us is True


class TestAThumbnailMirroredIntoTheBucket:
    """With S3 on, both sizes go to the bucket and nothing is kept on disk."""

    def test_both_sizes_are_uploaded(self, app, http_mock, bucket):
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=a_png(), headers={'content-type': 'image/png'}))

        file = url_to_thumbnail_file(URL)

        assert file is not None
        keys = keys_in(bucket)
        assert len(keys) == 2
        assert [key.endswith('.webp') for key in keys] == [True, True]
        assert sum(key.endswith('_512.webp') for key in keys) == 1

    def test_the_row_keeps_public_urls_and_not_paths(self, app, http_mock, bucket):
        """`File.delete_from_disk` tells a stored object from a local file by whether the column holds a URL."""
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=a_png(), headers={'content-type': 'image/png'}))

        file = url_to_thumbnail_file(URL)

        assert file.thumbnail_path.startswith('https://cdn.example/posts/')
        assert file.file_path.startswith('https://cdn.example/posts/')
        assert file.file_path.endswith('_512.webp')
        assert file.source_url == URL

    def test_the_two_columns_name_the_two_objects(self, app, http_mock, bucket):
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=a_png(), headers={'content-type': 'image/png'}))

        file = url_to_thumbnail_file(URL)

        assert sorted([s3_key_from_url(file.thumbnail_path),
                       s3_key_from_url(file.file_path)]) == keys_in(bucket)

    def test_the_key_is_shardedded_by_the_first_four_characters(self, app, http_mock,
                                                               bucket):
        """The same layout as the local directories, so an instance can move from one storage to the other."""
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=a_png(), headers={'content-type': 'image/png'}))

        url_to_thumbnail_file(URL)

        for key in keys_in(bucket):
            posts, first, second, name = key.split('/')
            assert posts == 'posts'
            assert len(first) == 2 and len(second) == 2
            assert name.startswith(first + second)

    def test_nothing_is_left_in_the_temporary_directory(self, app, http_mock, bucket):
        """A file left there would be a peer's bytes that no row names."""
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=a_png(), headers={'content-type': 'image/png'}))
        before = files_under(TMP_ROOT)

        url_to_thumbnail_file(URL)

        assert files_under(TMP_ROOT) == before

    def test_the_media_directory_is_not_written_to_at_all(self, app, http_mock,
                                                          bucket):
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=a_png(), headers={'content-type': 'image/png'}))
        before = files_under('app/static/media')

        url_to_thumbnail_file(URL)

        assert files_under('app/static/media') == before

    def test_the_bytes_are_only_ever_written_under_the_tmp_directory(
            self, app, http_mock, bucket, monkeypatch):
        """`open` is watched because every file is removed after its upload: one written elsewhere and then tidied away
        would leave no trace in a listing.
        """
        import builtins

        real_open = builtins.open
        written = []

        def recording_open(path, mode='r', *arguments, **keywords):
            if isinstance(path, str) and 'app/static' in path and \
                    ('w' in mode or 'a' in mode or '+' in mode):
                written.append(path)
            return real_open(path, mode, *arguments, **keywords)

        monkeypatch.setattr(builtins, 'open', recording_open)
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=a_png(), headers={'content-type': 'image/png'}))

        url_to_thumbnail_file(URL)

        assert written
        assert [path for path in written
                if not path.startswith(TMP_ROOT + '/')] == []

    def test_the_configured_medium_format_decides_the_extension(self, app, http_mock,
                                                                bucket, monkeypatch):
        monkeypatch.setitem(current_app.config, 'MEDIA_IMAGE_MEDIUM_FORMAT', 'PNG')
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=a_png(), headers={'content-type': 'image/png'}))

        file = url_to_thumbnail_file(URL)

        assert all(key.endswith('.png') for key in keys_in(bucket))
        assert file.file_path.endswith('_512.png')

    def test_the_sizes_are_recorded_from_the_resized_images(self, app, http_mock,
                                                            bucket):
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=a_png(size=(1200, 600)),
            headers={'content-type': 'image/png'}))

        file = url_to_thumbnail_file(URL)

        assert (file.thumbnail_width, file.thumbnail_height) == (170, 85)
        assert (file.width, file.height) == (512, 256)


class TestAnSvgMirroredIntoTheBucket:
    """An SVG skips Pillow and has no second size, so both columns name one object."""

    SVG_URL = 'https://thumbnails.example/remote.svg'
    PAYLOAD = (b'<svg xmlns="http://www.w3.org/2000/svg">'
               b'<rect width="1" height="1"/></svg>')

    def serve(self, http_mock):
        http_mock.get(self.SVG_URL).mock(return_value=httpx.Response(
            200, content=self.PAYLOAD,
            headers={'content-type': 'image/svg+xml'}))

    def test_one_object_is_uploaded(self, app, http_mock, bucket):
        self.serve(http_mock)

        file = url_to_thumbnail_file(self.SVG_URL)

        assert [key.endswith('.svg') for key in keys_in(bucket)] == [True]
        assert file.thumbnail_path == file.file_path

    def test_the_script_is_still_removed_before_it_is_uploaded(self, app, http_mock,
                                                              bucket):
        """What is uploaded is served from the instance's own CDN hostname."""
        http_mock.get(self.SVG_URL).mock(return_value=httpx.Response(
            200,
            content=b'<svg xmlns="http://www.w3.org/2000/svg">'
                    b'<script>alert(1)</script><rect width="1" height="1"/></svg>',
            headers={'content-type': 'image/svg+xml'}))

        url_to_thumbnail_file(self.SVG_URL)

        key = keys_in(bucket)[0]
        body = bucket.get_object(Bucket='pyfedi-test', Key=key)['Body'].read()
        assert b'script' not in body.lower()
        assert b'<rect' in body

    def test_no_width_is_recorded(self, app, http_mock, bucket):
        """Pillow never opens it, and the size is not guessed from the document."""
        self.serve(http_mock)

        file = url_to_thumbnail_file(self.SVG_URL)

        assert (file.width, file.height) == (None, None)
        assert (file.thumbnail_width, file.thumbnail_height) == (None, None)

    def test_nothing_is_left_in_the_temporary_directory(self, app, http_mock, bucket):
        self.serve(http_mock)
        before = files_under(TMP_ROOT)

        url_to_thumbnail_file(self.SVG_URL)

        assert files_under(TMP_ROOT) == before


class TestWhatIsNotUploaded:
    """Bodies that are no safe image never reach the bucket."""

    def test_a_body_pillow_refuses(self, app, http_mock, bucket):
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=b'<html><script>alert(document.domain)</script>',
            headers={'content-type': 'image/png'}))
        before = files_under(TMP_ROOT)

        assert url_to_thumbnail_file(URL) is None
        assert keys_in(bucket) == []
        assert files_under(TMP_ROOT) == before

    def test_an_unsanitizable_svg(self, app, http_mock, bucket):
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=b'<!DOCTYPE svg [<!ENTITY x "y">]><svg/>',
            headers={'content-type': 'image/svg+xml'}))
        before = files_under(TMP_ROOT)

        assert url_to_thumbnail_file(URL) is None
        assert keys_in(bucket) == []
        assert files_under(TMP_ROOT) == before

    def test_a_response_that_is_not_an_image(self, app, http_mock, bucket):
        http_mock.get(URL).mock(return_value=httpx.Response(
            200, content=b'{}', headers={'content-type': 'application/json'}))

        assert url_to_thumbnail_file(URL) is None
        assert keys_in(bucket) == []
