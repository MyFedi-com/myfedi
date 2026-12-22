"""`GET /c2s/video/<post id>/<reader id>.<expires>.<signature>` (spec docs/superpowers/specs/2026-12-22-c2s-video-copies-design.md V3): a
reader plays the copy of another server's video at the address their read named. The copy directory is a tmp_path put
in VIDEO_COPY_DIR, Redis is `redis_double`'s fakeredis, and the task is never run: `copy_task.delay` is recorded."""
import os
import time
from types import SimpleNamespace

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app import db
from app.onion_media_routes import RETRY_AV, SANDBOX, TOUCH_AFTER
from app import video_copy
from app.video_copy import address, copy_path, remember_dead, source_path
from app.video_copy_fill import copy_task
from app.video_copy_routes import ACCEL_STORE
from tests.factories import make_banned_instance
from tests.test_video_copy import video, world   # noqa: F401 -- `world` is a fixture these tests use

FILE = 'https://files.example/v.mp4'


@pytest.fixture
def store(app, tmp_path, monkeypatch, redis_double):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_DIR', str(tmp_path))
    return tmp_path


@pytest.fixture
def queued(monkeypatch):
    calls = []
    monkeypatch.setattr(copy_task, 'delay', calls.append)
    return calls


def path_of(post, reader) -> str:
    return address(post.id, reader.id, '')


def play(app, path, method='GET'):
    return app.test_client().open(path, method=method)


def ready(store, post, age=60, source=None):
    """The post's copy, made from `source` (its url unless given), last played `age` seconds ago."""
    source_path(store, post.id).write_text(post.url if source is None else source)
    copy = copy_path(store, post.id)
    copy.write_bytes(b'video')
    stamp = time.time() - age
    os.utime(copy, (stamp, stamp))
    return copy


# ------------------------------------------------------------------------------------------------------- a play


@pytest.mark.parametrize('method', ['GET', 'HEAD'])
def test_a_ready_copy_is_handed_to_the_web_server_by_its_file_name(app, world, store, queued, method):  # noqa: F811
    post = video(world, FILE)
    ready(store, post)
    response = play(app, path_of(post, world.reader), method)
    assert response.status_code == 200 and response.get_data() == b''
    assert response.headers['X-Accel-Redirect'] == f'/{post.id}.mp4'
    assert response.headers['X-Accel-Store'] == ACCEL_STORE == 'video_copies'
    assert response.headers['X-Content-Type-Options'] == 'nosniff'
    assert response.headers['Content-Security-Policy'] == SANDBOX
    assert queued == []


def test_a_play_refreshes_the_last_play_at_most_once_an_hour(app, world, store, queued):  # noqa: F811
    post = video(world, FILE)
    copy = ready(store, post, age=TOUCH_AFTER - 60)
    before = copy.stat().st_mtime
    play(app, path_of(post, world.reader))
    assert copy.stat().st_mtime == before
    copy = ready(store, post, age=TOUCH_AFTER + 60)
    play(app, path_of(post, world.reader))
    assert time.time() - copy.stat().st_mtime < 60


def test_a_copy_evicted_before_its_refresh_is_still_handed_over(app, world, store, queued, monkeypatch):  # noqa: F811
    post = video(world, FILE)
    ready(store, post, age=TOUCH_AFTER + 60)

    def utime(*args, **kwargs):
        raise FileNotFoundError('evicted')
    monkeypatch.setattr('app.video_copy_routes.os.utime', utime)
    assert play(app, path_of(post, world.reader)).status_code == 200


def test_no_copy_yet_queues_one_per_post_and_asks_to_come_back(app, world, store, queued):  # noqa: F811
    post = video(world, FILE)
    for _ in range(3):
        response = play(app, path_of(post, world.reader))
        assert response.status_code == 503 and response.headers['Retry-After'] == str(RETRY_AV)
    assert queued == [post.id]


def test_a_fediverse_video_is_queued_too(app, world, store, queued):  # noqa: F811
    object_id = 'https://tube.example/videos/watch/9'
    post = video(world, object_id, ap_id=object_id)
    assert play(app, path_of(post, world.reader)).status_code == 503 and queued == [post.id]


def test_a_copy_that_failed_within_the_hour_is_404_and_nothing_is_queued(app, world, store, queued):  # noqa: F811
    post = video(world, FILE)
    remember_dead(post.id)
    assert play(app, path_of(post, world.reader)).status_code == 404 and queued == []


def test_a_store_that_cannot_answer_is_404(app, world, store, queued, monkeypatch):  # noqa: F811
    class Down:
        def __getattr__(self, name):
            def refuse(*args, **kwargs):
                raise RedisConnectionError('down')
            return refuse
    post = video(world, FILE)
    monkeypatch.setattr('app.redis_client', Down())
    assert play(app, path_of(post, world.reader)).status_code == 404 and queued == []


def test_a_copy_made_from_the_url_the_post_had_before_is_deleted_and_made_again(app, world, store,  # noqa: F811
                                                                                 queued, monkeypatch):
    """A: its url changed in a process that could not delete the copy; never the old video under the new url."""
    post = video(world, FILE)
    copy = ready(store, post, source='https://files.example/old.mp4')
    response = play(app, path_of(post, world.reader))
    assert response.status_code == 503 and queued == [post.id]
    assert not copy.exists() and not source_path(store, post.id).exists()


def test_a_stale_copy_that_cannot_be_deleted_is_still_not_served(app, world, store, queued, monkeypatch):  # noqa: F811
    post = video(world, FILE)
    ready(store, post, source='https://files.example/old.mp4')

    def drop(directory, post_id):
        raise PermissionError('locked')
    monkeypatch.setattr('app.video_copy_routes.drop', drop)
    assert play(app, path_of(post, world.reader)).status_code == 503 and queued == [post.id]


def test_an_expired_address_is_404(app, world, store, queued, monkeypatch):  # noqa: F811
    post = video(world, FILE)
    ready(store, post)
    path = path_of(post, world.reader)
    expires = int(path.rsplit('/', 1)[1].split('.')[1])
    monkeypatch.setattr(video_copy, 'time', SimpleNamespace(time=lambda: expires))
    assert play(app, path).status_code == 404 and queued == []


# --------------------------------------------------------------------------------------------------- refusals


def test_a_wrong_signature_is_404(app, world, store, queued):  # noqa: F811
    post, other = video(world, FILE), video(world, 'https://files.example/w.mp4')
    ready(store, post)
    signature = path_of(other, world.reader).rsplit('/', 1)[1]
    expires = signature.split('.')[1]
    for path in (f'/c2s/video/{post.id}/{signature}', f'/c2s/video/{post.id}/{world.reader.id}.{expires}.' + 'a' * 64,
                 f'/c2s/video/{post.id}/{world.reader.id}.' + 'a' * 64,
                 f'/c2s/video/{post.id}/x', f'/c2s/video/0/{signature}', f'/c2s/video/{2 ** 40}/{signature}'):
        assert play(app, path).status_code == 404
    assert queued == []


@pytest.mark.parametrize('gone', ['deleted', 'banned', 'purged', 'login_disabled', 'unverified', 'lapsed'])
def test_a_reader_who_could_not_sign_in_is_404(app, world, store, queued, gone, monkeypatch):  # noqa: F811
    post = video(world, FILE)
    ready(store, post)
    path = path_of(post, world.reader)
    if gone == 'purged':
        db.session.delete(world.reader)
    elif gone == 'unverified':
        world.reader.verified = False
    elif gone == 'lapsed':
        monkeypatch.setattr(type(world.reader), 'access_has_lapsed', lambda self: True)
    else:
        setattr(world.reader, gone, True)
    db.session.commit()
    assert play(app, path).status_code == 404


def test_a_reader_who_may_no_longer_read_the_post_is_404(app, world, store, queued):  # noqa: F811
    post = video(world, FILE)
    ready(store, post)
    world.group.private = True   # and the reader is no member
    db.session.commit()
    assert play(app, path_of(post, world.reader)).status_code == 404


@pytest.mark.parametrize('change', [{'deleted': True}, {'url': 'https://www.youtube.com/watch?v=x'}])
def test_a_post_that_is_no_longer_v1_is_404(app, world, store, queued, change):  # noqa: F811
    post = video(world, FILE)
    path = path_of(post, world.reader)
    for column, value in change.items():
        setattr(post, column, value)
    db.session.commit()
    assert play(app, path).status_code == 404 and queued == []


def test_a_post_on_a_server_banned_since_is_404(app, world, store, queued):  # noqa: F811
    post = video(world, FILE)
    ready(store, post)
    make_banned_instance('files.example')
    assert play(app, path_of(post, world.reader)).status_code == 404


def test_nothing_is_served_while_the_feature_is_off_or_its_directory_is_absent(app, world, monkeypatch,  # noqa: F811
                                                                               tmp_path, redis_double, queued):
    post = video(world, FILE)
    monkeypatch.setitem(app.config, 'VIDEO_COPY_DIR', None)
    assert play(app, path_of(post, world.reader)).status_code == 404
    monkeypatch.setitem(app.config, 'VIDEO_COPY_DIR', str(tmp_path / 'locked'))
    assert play(app, path_of(post, world.reader)).status_code == 404
    assert queued == [] and not (tmp_path / 'locked').exists()


def test_the_address_needs_no_session_and_no_token(app, world, store, queued, monkeypatch):  # noqa: F811
    """A reader's player fetches it as it is: the signature is its gate, on a domain that requires login to browse
    too."""
    post = video(world, FILE)
    ready(store, post)
    monkeypatch.setattr('app.login_gate.login_required_here', lambda: True)
    assert play(app, path_of(post, world.reader)).status_code == 200
