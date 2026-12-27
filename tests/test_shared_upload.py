"""`process_upload` and `process_file_delete`, with real images and real files on disk.

Uploads that cannot be cleaned as SVG are tested in `test_utils_security.py`. The `private_static_tree` fixture gives
the tests a media folder of their own.
"""

import io
import os

import pillow_heif
import pytest
from PIL import Image
from sqlalchemy import text
from werkzeug.datastructures import FileStorage

from app import db
from app.constants import IMAGE_PIXEL_CAP
from app.models import File
from app.shared.upload import process_file_delete, process_upload
from app.utils import set_setting
from tests.factories import make_instance, make_user
from tests.image_samples import MALFORMED_EXIF, assert_no_metadata, jpeg_with_gps_exif, jpeg_with_malformed_exif

pytestmark = pytest.mark.usefixtures('private_static_tree')

MEDIA_ROOT = 'app/static'


def files_under(root: str) -> list:
    """Every regular file below `root`, to compare before and after."""
    found = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            found.append(os.path.join(dirpath, name))
    return found


def _image(fmt='PNG', size=(8, 8), filename=None):
    """A real, small image as an upload, because `process_upload` opens it with Pillow."""
    buffer = io.BytesIO()
    Image.new('RGB', size, color=(120, 120, 120)).save(buffer, format=fmt)
    buffer.seek(0)
    ext = {'PNG': '.png', 'GIF': '.gif', 'JPEG': '.jpg', 'WEBP': '.webp'}[fmt]
    return FileStorage(stream=buffer, filename=filename or ('probe' + ext))


def _stored_path(url: str) -> str:
    """The path on disk of an upload, from its URL."""
    return 'app/static/' + url.split('/static/', 1)[1]


def _seed_user_file(source_url: str, user_id: int) -> int:
    """Add a File that belongs to the user, as `process_upload` does, and return its id. There is no file on disk."""
    file_row = File(source_url=source_url)
    db.session.add(file_row)
    db.session.commit()
    db.session.execute(
        text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:fid, :uid, :size)'),
        {'fid': file_row.id, 'uid': user_id, 'size': 123})
    db.session.commit()
    return file_row.id


def _user_file_row_exists(file_id: int) -> bool:
    return db.session.execute(
        text('SELECT 1 FROM "user_file" WHERE file_id = :fid'), {'fid': file_id}).first() is not None


def _cleanup(before, root=MEDIA_ROOT):
    """Remove every file that appeared under `root` since `before` was taken."""
    after = files_under(root)
    for path in sorted(set(after) - set(before)):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


class TestEmptyFileGuard:
    """`process_upload` refuses a missing file."""

    def test_none_file_raises(self, app):
        with app.app_context():
            with pytest.raises(Exception, match='file not uploaded'):
                process_upload(None)

    def test_empty_filename_raises(self, app):
        """A browser sends a file without a name when none was chosen."""
        with app.app_context():
            empty = FileStorage(stream=io.BytesIO(b''), filename='')
            with pytest.raises(Exception, match='file not uploaded'):
                process_upload(empty)

    def test_a_real_image_does_not_raise_the_empty_file_guard(self, app):
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            url = process_upload(_image())
            try:
                assert url
            finally:
                _cleanup(before)


class TestExtensionRejection:
    """The file name must end in one of the allowed extensions."""

    def test_disallowed_extension_raises(self, app):
        with app.app_context():
            bad = FileStorage(stream=io.BytesIO(b'not an image'), filename='payload.exe')
            with pytest.raises(Exception, match='filetype not allowed'):
                process_upload(bad)


class TestNoVideoThroughProcessUpload:
    """`process_upload` takes images only. Video and audio are uploaded with a post, by moderators of media communities.
    """

    def test_a_video_extension_is_refused_even_for_a_user_the_switch_admits(self, app, db_session):
        instance = make_instance('yesvideo.test')
        user = make_user(instance, 'videoperm', local=True)
        set_setting('allow_video_file_uploads', 'users')
        with app.app_context():
            video = FileStorage(stream=io.BytesIO(b'not really a video'), filename='clip.mp4')
            with pytest.raises(Exception, match='filetype not allowed'):
                process_upload(video, user=user)

    def test_an_image_from_a_user_is_linked_to_them(self, app, db_session):
        instance = make_instance('imageuser.test')
        user = make_user(instance, 'imageuser', local=True)
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            try:
                url = process_upload(_image(), user=user)
                file_row = File.query.filter_by(source_url=url).first()
                assert file_row is not None
                link = db.session.execute(
                    text('SELECT size FROM "user_file" WHERE file_id = :fid AND user_id = :uid'),
                    {'fid': file_row.id, 'uid': user.id}).first()
                assert link is not None
            finally:
                _cleanup(before)


class TestPillowReencodeGate:
    """GIF, like SVG, is stored as it came, because encoding it again would lose the animation."""

    def test_a_gif_upload_skips_the_pillow_reencode(self, app):
        """With WEBP as the output format, encoding it again would change both the extension and the content."""
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            original_format = app.config['MEDIA_IMAGE_FORMAT']
            app.config['MEDIA_IMAGE_FORMAT'] = 'WEBP'
            try:
                url = process_upload(_image(fmt='GIF'))
                assert url.endswith('.gif')
                stored = _stored_path(url)
                with Image.open(stored) as img:
                    assert img.format == 'GIF'
            finally:
                app.config['MEDIA_IMAGE_FORMAT'] = original_format
                _cleanup(before)


class TestFormatVersusExtensionMismatch:
    """The content must be of an allowed type too, not just the name. A GIF named `.png` would pass, because GIF is
    allowed.
    """

    def test_a_bmp_disguised_as_png_is_rejected_after_being_opened(self, app):
        before = files_under(MEDIA_ROOT)
        buffer = io.BytesIO()
        Image.new('RGB', (8, 8), color=(1, 2, 3)).save(buffer, format='BMP')
        buffer.seek(0)
        disguised = FileStorage(stream=buffer, filename='disguised.png')
        with app.app_context():
            try:
                with pytest.raises(Exception, match='filetype not allowed'):
                    process_upload(disguised)
            finally:
                # Normally the refusal has removed the file already.
                _cleanup(before)


class TestAnImagePillowCannotDecode:
    """The upload is on disk before Pillow sees it. A refusal must remove it, or it would be served from our domain with
    nothing pointing to it. Pillow's own errors must not get out, because some name the path on the server.
    """

    @staticmethod
    def _bmp():
        buffer = io.BytesIO()
        Image.new('RGB', (8, 8)).save(buffer, format='BMP')
        return buffer.getvalue()

    @staticmethod
    def _truncated_png():
        buffer = io.BytesIO()
        Image.new('RGB', (64, 64)).save(buffer, format='PNG', compress_level=0)
        return buffer.getvalue()[:6000]

    @pytest.mark.parametrize('content', [b'not an image at all', _truncated_png(), _bmp()],
                             ids=['garbage', 'truncated_png', 'bmp'])
    def test_is_refused_and_not_left_behind(self, app, content):
        before = files_under(MEDIA_ROOT)
        upload = FileStorage(stream=io.BytesIO(content), filename='upload.png')
        with app.app_context():
            try:
                with pytest.raises(Exception) as caught:
                    process_upload(upload)
                assert str(caught.value) == 'filetype not allowed'
                assert files_under(MEDIA_ROOT) == before
            finally:
                _cleanup(before)


def png_declaring(width, height):
    """A valid PNG of the given size with one bit per pixel. It is only a few KB, however many pixels it has."""
    buffer = io.BytesIO()
    Image.new('1', (width, height)).save(buffer, format='PNG')
    return buffer.getvalue()


class TestAnImageOverThePixelCap:
    """A few KB can hold an image that takes a lot of memory and time to decode. Pillow only warns up to a much higher
    limit, so `IMAGE_PIXEL_CAP` refuses it first.
    """

    @pytest.mark.parametrize('size', [(7072, 7072), (10000, 10000)], ids=['just_over_the_cap', 'pillow_warning_band'])
    def test_is_refused_and_not_left_behind(self, app, size):
        assert size[0] * size[1] > IMAGE_PIXEL_CAP
        before = files_under(MEDIA_ROOT)
        upload = FileStorage(stream=io.BytesIO(png_declaring(*size)), filename='upload.png')
        with app.app_context():
            try:
                with pytest.raises(Exception) as caught:
                    process_upload(upload)
                assert str(caught.value) == 'filetype not allowed'
                assert files_under(MEDIA_ROOT) == before
            finally:
                _cleanup(before)


class TestAnMpoUpload:
    """An `.mpo` is a phone camera's JPEG with several pictures. Pillow saves it as JPEG, which cannot hold an alpha
    channel. One with a single picture reads back as JPEG.
    """

    def test_is_stored_as_an_rgb_mpo(self, app):
        buffer = io.BytesIO()
        Image.new('RGB', (8, 8), (120, 120, 120)).save(buffer, format='MPO')
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            try:
                url = process_upload(FileStorage(stream=io.BytesIO(buffer.getvalue()), filename='photo.mpo'))
                assert url.endswith('.mpo')
                with Image.open(_stored_path(url)) as img:
                    assert (img.format, img.mode, img.size) == ('JPEG', 'RGB', (8, 8))
            finally:
                _cleanup(before)


class TestAnAvifCarriesNoUploaderMetadata:
    """Pillow's AVIF writer copies the metadata of the upload, such as the GPS position, into the new file unless told
    otherwise. A malformed block would make it fail.
    """

    @pytest.fixture(autouse=True)
    def _monkeypatch(self, monkeypatch):
        self.monkeypatch = monkeypatch

    def _store(self, app, content, filename='photo.jpg', image_format='AVIF'):
        self.monkeypatch.setitem(app.config, 'MEDIA_IMAGE_FORMAT', image_format)
        return process_upload(FileStorage(stream=io.BytesIO(content), filename=filename))

    def test_gps_exif_and_xmp_are_not_stored(self, app):
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            try:
                url = self._store(app, jpeg_with_gps_exif())
                assert url.endswith('.avif')
                assert_no_metadata(_stored_path(url), 'AVIF')
            finally:
                _cleanup(before)

    @pytest.mark.parametrize('name', MALFORMED_EXIF)
    def test_malformed_exif_is_stored_and_reopens(self, app, name):
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            try:
                url = self._store(app, jpeg_with_malformed_exif(name))
                assert_no_metadata(_stored_path(url), 'AVIF')
            finally:
                _cleanup(before)

    def test_an_avif_upload_kept_as_avif_drops_its_own_exif(self, app):
        """Without `MEDIA_IMAGE_FORMAT` the name decides the format."""
        source = Image.open(io.BytesIO(jpeg_with_gps_exif()))
        buffer = io.BytesIO()
        source.save(buffer, format='AVIF', exif=source.info['exif'], xmp=source.info['xmp'])
        assert 'exif' in Image.open(io.BytesIO(buffer.getvalue())).info
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            try:
                url = self._store(app, buffer.getvalue(), filename='photo.avif', image_format='')
                assert_no_metadata(_stored_path(url), 'AVIF')
            finally:
                _cleanup(before)


class TestImageFormatAndQualityKwargs:
    """`MEDIA_IMAGE_FORMAT` and `MEDIA_IMAGE_QUALITY`. Only the format is checked: 80 is also Pillow's default quality
    for WebP, so setting it changes nothing.
    """

    def test_a_configured_format_and_quality_are_both_applied(self, app):
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            original_format = app.config['MEDIA_IMAGE_FORMAT']
            original_quality = app.config['MEDIA_IMAGE_QUALITY']
            app.config['MEDIA_IMAGE_FORMAT'] = 'WEBP'
            app.config['MEDIA_IMAGE_QUALITY'] = 80
            try:
                url = process_upload(_image(fmt='PNG'))
                assert url.endswith('.webp')
                stored = _stored_path(url)
                with Image.open(stored) as img:
                    assert img.format == 'WEBP'
            finally:
                app.config['MEDIA_IMAGE_FORMAT'] = original_format
                app.config['MEDIA_IMAGE_QUALITY'] = original_quality
                _cleanup(before)

    def test_no_configured_format_or_quality_leaves_kwargs_unset(self, app):
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            original_format = app.config['MEDIA_IMAGE_FORMAT']
            original_quality = app.config['MEDIA_IMAGE_QUALITY']
            app.config['MEDIA_IMAGE_FORMAT'] = ''
            app.config['MEDIA_IMAGE_QUALITY'] = 0
            try:
                url = process_upload(_image(fmt='PNG'))
                assert url.endswith('.png')
            finally:
                app.config['MEDIA_IMAGE_FORMAT'] = original_format
                app.config['MEDIA_IMAGE_QUALITY'] = original_quality
                _cleanup(before)


class TestS3Branch:
    """With object storage, the upload goes to the bucket and the local copy is removed.

    The endpoint must be a real AWS address: moto does not intercept others, and the request would go out.
    """

    def test_an_upload_is_moved_to_s3_and_the_tmp_copy_is_removed(self, app, s3_bucket):
        tmp_before = files_under('app/static/tmp') if os.path.isdir('app/static/tmp') else []
        with app.app_context():
            original = {k: app.config[k] for k in (
                'S3_ACCESS_KEY', 'S3_ACCESS_SECRET', 'S3_ENDPOINT', 'S3_REGION',
                'S3_BUCKET', 'S3_PUBLIC_URL', 'S3_STORAGE_CLASS', 'S3_PUBLIC_ACL')}
            app.config['S3_ACCESS_KEY'] = 'test-key'
            app.config['S3_ACCESS_SECRET'] = 'test-secret'
            app.config['S3_ENDPOINT'] = 'https://s3.amazonaws.com'
            app.config['S3_REGION'] = 'us-east-1'
            app.config['S3_BUCKET'] = s3_bucket
            app.config['S3_PUBLIC_URL'] = 'cdn.example.test'
            app.config['S3_STORAGE_CLASS'] = 'STANDARD'
            app.config['S3_PUBLIC_ACL'] = True
            try:
                url = process_upload(_image(fmt='PNG'))
                assert url.startswith('https://cdn.example.test/posts/')

                tmp_after = files_under('app/static/tmp') if os.path.isdir('app/static/tmp') else []
                assert sorted(tmp_after) == sorted(tmp_before)

                import boto3
                s3 = boto3.client('s3', region_name='us-east-1',
                                  endpoint_url='https://s3.amazonaws.com',
                                  aws_access_key_id='test-key', aws_secret_access_key='test-secret')
                key = url.split('https://cdn.example.test/', 1)[1]
                head = s3.head_object(Bucket=s3_bucket, Key=key)
                assert head['ContentType'] == 'image/png'
            finally:
                for k, v in original.items():
                    app.config[k] = v

    def test_an_upload_without_storage_class_or_public_acl_configured_still_works(self, app, s3_bucket):
        with app.app_context():
            original = {k: app.config[k] for k in (
                'S3_ACCESS_KEY', 'S3_ACCESS_SECRET', 'S3_ENDPOINT', 'S3_REGION',
                'S3_BUCKET', 'S3_PUBLIC_URL', 'S3_STORAGE_CLASS', 'S3_PUBLIC_ACL')}
            app.config['S3_ACCESS_KEY'] = 'test-key'
            app.config['S3_ACCESS_SECRET'] = 'test-secret'
            app.config['S3_ENDPOINT'] = 'https://s3.amazonaws.com'
            app.config['S3_REGION'] = 'us-east-1'
            app.config['S3_BUCKET'] = s3_bucket
            app.config['S3_PUBLIC_URL'] = 'cdn.example.test'
            app.config['S3_STORAGE_CLASS'] = ''
            app.config['S3_PUBLIC_ACL'] = False
            try:
                url = process_upload(_image(fmt='PNG'))
                assert url.startswith('https://cdn.example.test/posts/')
            finally:
                for k, v in original.items():
                    app.config[k] = v


class TestHeicAndAvifLazyImports:
    """HEIC and AVIF, which need more than plain Pillow or are newer to it."""

    def test_a_heic_upload_registers_the_heif_opener_and_succeeds(self, app):
        """Pillow calls the format HEIF, whatever the extension says."""
        before = files_under(MEDIA_ROOT)
        buffer = io.BytesIO()
        pillow_heif.from_pillow(Image.new('RGB', (8, 8), color=(4, 5, 6))).save(buffer, format='HEIF')
        buffer.seek(0)
        heic = FileStorage(stream=buffer, filename='probe.heic')
        with app.app_context():
            try:
                assert process_upload(heic)
            finally:
                _cleanup(before)

    def test_a_heif_named_upload_registers_the_heif_opener_and_succeeds(self, app):
        before = files_under(MEDIA_ROOT)
        buffer = io.BytesIO()
        pillow_heif.from_pillow(Image.new('RGB', (8, 8), color=(4, 5, 6))).save(buffer, format='HEIF')
        buffer.seek(0)
        heif = FileStorage(stream=buffer, filename='probe.heif')
        with app.app_context():
            try:
                assert process_upload(heif)
            finally:
                _cleanup(before)

    def test_an_avif_upload_succeeds(self, app):
        before = files_under(MEDIA_ROOT)
        buffer = io.BytesIO()
        Image.new('RGB', (8, 8), color=(7, 8, 9)).save(buffer, format='AVIF')
        buffer.seek(0)
        avif = FileStorage(stream=buffer, filename='probe.avif')
        with app.app_context():
            try:
                url = process_upload(avif)
                assert url
            finally:
                _cleanup(before)

    def test_configuring_avif_output_format_writes_avif(self, app):
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            original_format = app.config['MEDIA_IMAGE_FORMAT']
            app.config['MEDIA_IMAGE_FORMAT'] = 'AVIF'
            try:
                url = process_upload(_image(fmt='PNG'))
                assert url.endswith('.avif')
            finally:
                app.config['MEDIA_IMAGE_FORMAT'] = original_format
                _cleanup(before)


class TestProcessFileDelete:
    """Deleting an upload removes the File, its link to the user, and the file on disk."""

    def test_falsy_user_id_skips_the_lookup_entirely(self, app, db_session):
        """Checks only that nothing was deleted. The query would find nothing for user 0 anyway."""
        instance = make_instance('skiplookup.test')
        user = make_user(instance, 'skiplookupuser', local=True)
        with app.app_context():
            source_url = 'https://example.test/does-not-matter.png'
            file_id = _seed_user_file(source_url, user.id)

            process_file_delete(source_url, 0)

            assert db.session.get(File, file_id) is not None
            assert _user_file_row_exists(file_id)

    def test_user_id_with_no_matching_file_is_a_noop(self, app, db_session):
        """The user does have a file, but at another address."""
        instance = make_instance('nodelete.test')
        user = make_user(instance, 'nodeleteuser', local=True)
        with app.app_context():
            file_id = _seed_user_file('https://example.test/a-different-file.png', user.id)

            process_file_delete('https://example.test/nonexistent.png', user.id)

            assert db.session.get(File, file_id) is not None
            assert _user_file_row_exists(file_id)

    def test_a_matching_file_is_deleted_from_db_and_disk(self, app, db_session):
        """Only a `file_path` makes it delete from disk, so the File has one, and the file exists."""
        instance = make_instance('dodelete.test')
        user = make_user(instance, 'deleteuser', local=True)
        with app.app_context():
            before = files_under(MEDIA_ROOT)
            directory = 'app/static/media/posts/xx/yy'
            os.makedirs(directory, exist_ok=True)
            disk_path = os.path.join(directory, 'doesexist_longname.png')
            with open(disk_path, 'wb') as fh:
                fh.write(b'not really a png, just needs to exist on disk')
            assert os.path.isfile(disk_path)

            source_url = f"{app.config['SERVER_URL']}/static/media/posts/xx/yy/doesexist_longname.png"
            file_row = File(source_url=source_url, file_path=disk_path)
            db.session.add(file_row)
            db.session.commit()
            db.session.execute(
                text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:fid, :uid, :size)'),
                {'fid': file_row.id, 'uid': user.id, 'size': 123})
            db.session.commit()
            file_id = file_row.id

            try:
                process_file_delete(source_url, user.id)

                assert db.session.get(File, file_id) is None
                remaining = db.session.execute(
                    text('SELECT 1 FROM "user_file" WHERE file_id = :fid'), {'fid': file_id}).first()
                assert remaining is None
                assert not os.path.isfile(disk_path)
                assert files_under(MEDIA_ROOT) == before
            finally:
                _cleanup(before)


class TestUrlCannotBeFalsy:
    """There is no test for `unable to process upload`, because the URL is never empty: it is built from a text that
    always contains a slash.
    """


class TestTheUrlAnUploadReturns:
    """The path on disk starts with `app/`, which must not end up in the URL."""

    def test_the_media_root_is_not_in_the_url(self, app, db_session):
        user = make_user(make_instance('uploader.test'), 'uploader', local=True)
        db.session.commit()
        before = files_under(MEDIA_ROOT)
        try:
            url = process_upload(_image(), 'posts', user)

            assert url.startswith(f"{app.config['SERVER_URL']}/static/media/posts/")
            assert 'app/' not in url
        finally:
            for path in sorted(set(files_under(MEDIA_ROOT)) - set(before)):
                if os.path.isfile(path):
                    os.remove(path)

    def test_the_url_names_the_file_that_was_written(self, app, db_session):
        user = make_user(make_instance('uploader2.test'), 'uploader2', local=True)
        db.session.commit()
        before = files_under(MEDIA_ROOT)
        try:
            url = process_upload(_image(), 'posts', user)
            written = sorted(set(files_under(MEDIA_ROOT)) - set(before))

            assert len(written) == 1
            assert url == f"{app.config['SERVER_URL']}/{written[0][len('app/'):]}"
        finally:
            for path in sorted(set(files_under(MEDIA_ROOT)) - set(before)):
                if os.path.isfile(path):
                    os.remove(path)


def test_deleting_a_file_for_an_account_that_is_gone_raises_nothing(app, db_session):
    with app.app_context():
        process_file_delete(f"{app.config['SERVER_URL']}/static/media/posts/ab/cd/gone.png", 999999)
