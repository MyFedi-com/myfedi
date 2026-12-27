"""Two parts of `app/utils.py`: `markdown_to_html` when markdown2 raises on a body, and `move_file_to_s3`, which copies
an upload to object storage and points the File row at it.
"""
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.models import File, Site
from app.utils import markdown_to_html, move_file_to_s3
from tests.factories import make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    return SimpleNamespace(app=app, site=g.site, baseline=api_baseline)


class TestMarkdownThatBreaksTheRenderer:
    """The body comes from a peer, and some real posts make markdown2 raise. The renderer retries with fewer extras,
    then renders nothing.
    """

    def test_ordinary_markdown_is_rendered(self, env):
        """The control for the fallbacks below."""
        assert '<strong>bold</strong>' in markdown_to_html('**bold**')

    def test_the_reduced_extras_are_tried_when_the_first_pass_raises(self, env):
        """The retry drops the two extras involved in the pygments error. The output is still rendered markdown, which
        shows it came from the second attempt.
        """
        calls = []
        real = __import__('markdown2').Markdown

        class Fussy(real):
            def convert(self, text):
                calls.append(sorted(self.extras))
                if len(calls) == 1:
                    raise TypeError('argument after ** must be a mapping')
                return super().convert(text)

        with patch('app.utils.markdown2.Markdown', Fussy):
            html = markdown_to_html('**bold**')

        assert len(calls) == 2
        assert set(calls[0]) - set(calls[1]) == {'markdown-in-html',
                                                 'fenced-code-blocks'}
        assert '<strong>bold</strong>' in html

    def test_a_body_that_defeats_both_attempts_renders_as_nothing(self, env):
        """An empty body is better than a 500 on every page the post appears on."""
        real = __import__('markdown2').Markdown

        class Broken(real):
            def convert(self, text):
                raise TypeError('argument after ** must be a mapping')

        with patch('app.utils.markdown2.Markdown', Broken):
            assert markdown_to_html('**bold**') == ''

    def test_a_second_failure_of_another_kind_is_also_swallowed(self, env):
        """The retry can fail differently from the first attempt, so its handler catches everything."""
        real = __import__('markdown2').Markdown
        calls = []

        class Awkward(real):
            def convert(self, text):
                calls.append(1)
                raise TypeError('first') if len(calls) == 1 else RuntimeError('second')

        with patch('app.utils.markdown2.Markdown', Awkward):
            assert markdown_to_html('**bold**') == ''

        assert len(calls) == 2

    def test_images_are_escaped_when_they_are_not_allowed(self, env):
        html = markdown_to_html('![x](https://example.com/x.png)', allow_img=False)

        assert '<img' not in html


class TestMovingAnUploadToObjectStorage:
    """`move_file_to_s3` handles a File's three paths in three nearly identical blocks, so the tests drive one path at a
    time: a mistake in one block does not show while the others work.
    """

    @pytest.fixture
    def configured(self, env, monkeypatch, tmp_path):
        for key, value in (('S3_ACCESS_KEY', 'a key'),
                           ('S3_ACCESS_SECRET', 'a secret'),
                           ('S3_ENDPOINT', 'https://s3.example'),
                           ('S3_BUCKET', 'a-bucket'),
                           ('S3_PUBLIC_URL', 'cdn.example')):
            monkeypatch.setitem(env.app.config, key, value)
        monkeypatch.setitem(env.app.config, 'S3_STORAGE_CLASS', '')
        monkeypatch.setitem(env.app.config, 'S3_PUBLIC_ACL', False)
        env.media = 'app/static/media/test-s3'
        os.makedirs(env.media, exist_ok=True)
        yield env
        for name in os.listdir(env.media):
            os.unlink(os.path.join(env.media, name))
        os.rmdir(env.media)

    def _file(self, env, **paths):
        written = {}
        for field, name in paths.items():
            path = f'{env.media}/{name}'
            with open(path, 'wb') as handle:
                handle.write(b'some bytes')
            written[field] = path
        row = File(source_url='https://test.piefed.local/original.png', **written)
        db.session.add(row)
        db.session.commit()
        return row

    class _S3:
        def __init__(self):
            self.uploads = []

        def upload_file(self, local, bucket, key, ExtraArgs=None):
            self.uploads.append(SimpleNamespace(local=local, bucket=bucket, key=key,
                                                extra=ExtraArgs))

    def test_the_thumbnail_is_uploaded_and_the_row_rewritten(self, configured):
        row = self._file(configured, thumbnail_path='thumb.png')
        local = row.thumbnail_path
        s3 = self._S3()

        move_file_to_s3(row.id, s3)

        assert [upload.key for upload in s3.uploads] == ['test-s3/thumb.png']
        assert s3.uploads[0].bucket == 'a-bucket'
        db.session.refresh(row)
        assert row.thumbnail_path == 'https://cdn.example/test-s3/thumb.png'
        assert not os.path.isfile(local)

    def test_the_local_copy_of_the_file_is_removed_too(self, configured):
        """Leaving the bytes behind would fill the disk the move is meant to empty."""
        row = self._file(configured, file_path='full.png')
        local = row.file_path
        s3 = self._S3()

        move_file_to_s3(row.id, s3)

        assert not os.path.isfile(local)

    @pytest.mark.parametrize('field,name', [('thumbnail_path', 'thumb.png'),
                                            ('source_url', 'source.png')])
    def test_no_block_sends_a_storage_class_or_an_acl_by_default(self, configured, field,
                                                                name):
        """An object must not become world-readable unless the admin asked for it."""
        path = f'{configured.media}/{name}'
        with open(path, 'wb') as handle:
            handle.write(b'some bytes')
        row = File(thumbnail_path=path,
                   source_url='https://test.piefed.local/original.png') \
            if field == 'thumbnail_path' else File(source_url=path)
        db.session.add(row)
        db.session.commit()
        s3 = self._S3()

        move_file_to_s3(row.id, s3)

        assert 'StorageClass' not in s3.uploads[0].extra
        assert 'ACL' not in s3.uploads[0].extra

    def test_the_file_itself_is_uploaded_too(self, configured):
        row = self._file(configured, file_path='full.png')
        s3 = self._S3()

        move_file_to_s3(row.id, s3)

        assert [upload.key for upload in s3.uploads] == ['test-s3/full.png']
        db.session.refresh(row)
        assert row.file_path == 'https://cdn.example/test-s3/full.png'

    def test_the_content_type_is_set_from_the_extension(self, configured):
        """The object is served with this type."""
        row = self._file(configured, file_path='full.png')
        s3 = self._S3()

        move_file_to_s3(row.id, s3)

        assert s3.uploads[0].extra['ContentType'] == 'image/png'

    def test_a_storage_class_is_passed_only_when_configured(self, configured,
                                                           monkeypatch):
        """Sending an empty `StorageClass` is an error at the provider."""
        row = self._file(configured, file_path='full.png')
        s3 = self._S3()

        move_file_to_s3(row.id, s3)
        assert 'StorageClass' not in s3.uploads[0].extra

        monkeypatch.setitem(configured.app.config, 'S3_STORAGE_CLASS', 'GLACIER')
        second = self._file(configured, file_path='another.png')
        move_file_to_s3(second.id, s3)

        assert s3.uploads[1].extra['StorageClass'] == 'GLACIER'

    def test_a_public_acl_is_attached_only_when_the_admin_asked_for_it(self, configured,
                                                                      monkeypatch):
        """`ACL: public-read` makes the object world-readable, so both settings are asserted."""
        row = self._file(configured, file_path='full.png')
        s3 = self._S3()

        move_file_to_s3(row.id, s3)
        assert 'ACL' not in s3.uploads[0].extra

        monkeypatch.setitem(configured.app.config, 'S3_PUBLIC_ACL', True)
        second = self._file(configured, file_path='another.png')
        move_file_to_s3(second.id, s3)

        assert s3.uploads[1].extra['ACL'] == 'public-read'

    def test_the_source_url_can_itself_be_a_local_path(self, configured):
        """`source_url` usually holds a remote URL, but for an image uploaded here it can be a local path."""
        path = f'{configured.media}/source.png'
        with open(path, 'wb') as handle:
            handle.write(b'some bytes')
        row = File(source_url=path)
        db.session.add(row)
        db.session.commit()
        s3 = self._S3()

        move_file_to_s3(row.id, s3)

        assert [upload.key for upload in s3.uploads] == ['test-s3/source.png']
        db.session.refresh(row)
        assert row.source_url == 'https://cdn.example/test-s3/source.png'

    @pytest.mark.parametrize('field,name', [('thumbnail_path', 'thumb.png'),
                                            ('source_url', 'source.png')])
    def test_every_block_honours_the_storage_class_and_the_acl(self, configured,
                                                              monkeypatch, field, name):
        """Each block reads the two settings itself, so each is checked."""
        monkeypatch.setitem(configured.app.config, 'S3_STORAGE_CLASS', 'GLACIER')
        monkeypatch.setitem(configured.app.config, 'S3_PUBLIC_ACL', True)
        path = f'{configured.media}/{name}'
        with open(path, 'wb') as handle:
            handle.write(b'some bytes')
        row = File(**{field: path}) if field != 'thumbnail_path' else File(
            thumbnail_path=path, source_url='https://test.piefed.local/original.png')
        db.session.add(row)
        db.session.commit()
        s3 = self._S3()

        move_file_to_s3(row.id, s3)

        assert s3.uploads[0].extra['StorageClass'] == 'GLACIER'
        assert s3.uploads[0].extra['ACL'] == 'public-read'

    def test_a_path_that_is_already_a_url_is_left_alone(self, configured):
        """A second call must not try to upload a URL. The media prefix check would refuse this one too."""
        row = File(file_path='https://cdn.example/already/there.png',
                   source_url='https://test.piefed.local/original.png')
        db.session.add(row)
        db.session.commit()
        s3 = self._S3()

        move_file_to_s3(row.id, s3)

        assert s3.uploads == []
        db.session.refresh(row)
        assert row.file_path == 'https://cdn.example/already/there.png'

    def test_a_path_outside_the_media_directory_is_left_alone(self, configured):
        """Uploading any other path, such as a template or a config file, would publish it."""
        row = File(file_path='app/static/images/logo.png',
                   source_url='https://test.piefed.local/original.png')
        db.session.add(row)
        db.session.commit()
        s3 = self._S3()

        move_file_to_s3(row.id, s3)

        assert s3.uploads == []

    def test_a_row_whose_bytes_are_gone_is_left_alone(self, configured):
        """`delete_from_disk` leaves the row, so a File pointing at a deleted path is an ordinary state."""
        row = self._file(configured, file_path='full.png')
        os.unlink(row.file_path)
        s3 = self._S3()

        move_file_to_s3(row.id, s3)

        assert s3.uploads == []

    def test_nothing_happens_when_s3_is_not_configured(self, env, monkeypatch):
        monkeypatch.setitem(env.app.config, 'S3_ACCESS_KEY', '')
        os.makedirs('app/static/media/test-s3-off', exist_ok=True)
        path = 'app/static/media/test-s3-off/whatever.png'
        # The bytes have to exist, or the missing-file check would stop the upload and hide the S3 check.
        with open(path, 'wb') as handle:
            handle.write(b'some bytes')
        row = File(file_path=path,
                   source_url='https://test.piefed.local/original.png')
        db.session.add(row)
        db.session.commit()
        s3 = self._S3()

        try:
            move_file_to_s3(row.id, s3)

            assert s3.uploads == []
            assert os.path.isfile(path)
        finally:
            if os.path.isfile(path):
                os.unlink(path)
            os.rmdir('app/static/media/test-s3-off')

    def test_a_file_id_nobody_holds_is_harmless(self, configured):
        """The id comes from a queued task, so the row may be gone."""
        s3 = self._S3()

        move_file_to_s3(999999, s3)

        assert s3.uploads == []
