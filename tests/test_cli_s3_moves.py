"""Two of the one-off commands that move stored media to S3 (app/cli.py): `move-files-to-s3` (community and user images)
and `move-more-post-images-to-s3` (files still served from /static/media).
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import cli, db
from app.models import File, utcnow
from tests.factories import make_community, make_instance, make_user

SERVER = 'test.piefed.local'


class FakeS3:
    """A boto3 S3 client that records its uploads, or fails each one when `refuse` is set."""
    def __init__(self, refuse=False):
        self.refuse = refuse
        self.uploads = []
        self.closed = False

    def upload_file(self, local, bucket, key, ExtraArgs=None):
        if self.refuse:
            raise ConnectionError('endpoint unreachable')
        self.uploads.append((local, bucket, key, ExtraArgs))

    def close(self):
        self.closed = True


@pytest.fixture
def s3(app, db_session, monkeypatch):
    """The FakeS3 the commands will get, with S3 configured."""
    client = FakeS3()
    made = []

    def session():
        return SimpleNamespace(client=lambda **kwargs: made.append(kwargs) or client)
    monkeypatch.setattr(cli.boto3.session, 'Session', session)
    monkeypatch.setattr(cli, 'sleep', lambda seconds: None)
    for key, value in {'S3_BUCKET': 'media', 'S3_PUBLIC_URL': 'media.example', 'S3_REGION': 'auto',
                       'S3_ENDPOINT': 'https://s3.example', 'S3_ACCESS_KEY': 'k', 'S3_ACCESS_SECRET': 's'}.items():
        monkeypatch.setitem(app.config, key, value)
    cli.register(app)
    return client


def test_move_files_to_s3_moves_community_and_recent_user_images(app, s3, monkeypatch):
    instance = make_instance(SERVER, software='piefed')
    founder = make_user(instance, 'founder', local=True)
    files = [File(source_url=f'https://{SERVER}/static/media/{n}.png') for n in range(5)]
    db.session.add_all(files)
    db.session.commit()
    community, banned, plain = make_community('art'), make_community('gone'), make_community('plain')
    community.icon_id, community.image_id = files[0].id, files[1].id
    banned.icon_id, banned.banned = files[2].id, True
    founder.avatar_id, founder.cover_id, founder.last_seen = files[3].id, files[4].id, utcnow()
    away = make_user(instance, 'away', local=True)
    away.avatar_id, away.last_seen = files[2].id, utcnow() - timedelta(days=181)
    db.session.commit()
    moved = []
    monkeypatch.setattr(cli, 'move_file_to_s3', lambda file_id, client: moved.append(file_id))

    result = app.test_cli_runner().invoke(args=['move-files-to-s3'])

    assert result.exception is None, result.exception
    assert moved == [files[0].id, files[1].id, files[3].id, files[4].id]
    assert f'Moved image for community {community.link()}' in result.output
    assert f'Moved image for user {founder.link()}' in result.output
    assert plain.link() not in result.output and s3.closed


@pytest.fixture
def stored(app, s3, monkeypatch, tmp_path):
    """Three File records: one whose file is on disk, one whose file is gone, and one on another host."""
    monkeypatch.chdir(tmp_path)
    local = tmp_path / 'app' / 'static' / 'media' / 'posts' / 'ab'
    local.mkdir(parents=True)
    (local / 'cat.png').write_bytes(b'\x89PNG\r\n\x1a\n')
    present = File(source_url=f'https://{SERVER}/static/media/posts/ab/cat.png')
    missing = File(source_url=f'https://{SERVER}/static/media/posts/ab/gone.png')
    elsewhere = File(source_url='https://cdn.example/static/media/posts/ab/x.png')
    db.session.add_all([present, missing, elsewhere])
    db.session.commit()
    return SimpleNamespace(present=present, missing=missing, elsewhere=elsewhere, path=local / 'cat.png')


def test_move_more_post_images_uploads_each_local_file_and_points_its_record_at_s3(app, s3, stored, monkeypatch):
    monkeypatch.setitem(app.config, 'S3_STORAGE_CLASS', 'STANDARD_IA')
    monkeypatch.setitem(app.config, 'S3_PUBLIC_ACL', True)

    result = app.test_cli_runner().invoke(args=['move-more-post-images-to-s3'])

    assert result.exception is None, result.exception
    assert s3.uploads == [('app/static/media/posts/ab/cat.png', 'media', 'posts/ab/cat.png',
                           {'ContentType': 'image/png', 'StorageClass': 'STANDARD_IA', 'ACL': 'public-read'})]
    db.session.expire_all()
    assert db.session.get(File, stored.present.id).source_url == 'https://media.example/posts/ab/cat.png'
    assert not stored.path.exists()
    assert db.session.get(File, stored.missing.id).source_url.endswith('/static/media/posts/ab/gone.png')
    assert 'Could not find app/static/media/posts/ab/gone.png' in result.output
    assert db.session.get(File, stored.elsewhere.id).source_url.startswith('https://cdn.example/')


def test_a_failed_upload_keeps_the_local_file_and_its_record(app, s3, stored):
    """Deleting the file or changing the record after a failed upload would lose the image."""
    s3.refuse = True

    result = app.test_cli_runner().invoke(args=['move-more-post-images-to-s3'])

    assert result.exception is None, result.exception
    assert 'Error uploading app/static/media/posts/ab/cat.png: endpoint unreachable' in result.output
    assert stored.path.exists()
    db.session.expire_all()
    assert db.session.get(File, stored.present.id).source_url == f'https://{SERVER}/static/media/posts/ab/cat.png'
