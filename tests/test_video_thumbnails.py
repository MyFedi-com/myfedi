"""A picture for a video post that came without one (spec 2026-12-12-video-post-thumbnails-design.md).

A YouTube link gets img.youtube.com's thumbnail, a link straight to a video file a frame of its head taken by the real
ffmpeg from the tiny fixtures in tests/fixtures/media, served by respx. The resizer (make_image_sizes_async) is
recorded, not run: what is asserted is the picture it is asked to copy and what is kept when it did or did not.
"""
import os
import re
from itertools import count

import httpx
import pytest
from sqlalchemy import select

import app.activitypub.util as activitypub_util
import app.shared.post as post_module
from app import cli, db
from app.activitypub.util import create_post
from app.constants import POST_TYPE_LINK, POST_TYPE_VIDEO, SRC_API
from app.models import File, Post
from app.shared import media as shared_media
from app.shared.ffmpeg import MediaToolError
from app.shared.media import (COPY, FRAME, NEW, queue_video_thumbnail, video_thumbnail_kind, wants_video_thumbnail,
                              youtube_thumbnail_url)
from app.shared.post import edit_post
from app.shared.tasks import media as media_tasks
from app.shared.tasks.media import video_thumbnail
from app.utils import set_setting, utcnow
from tests.factories import make_community, make_community_member, make_instance, make_post, make_user
from tests.test_shared_post_edit import _api_input, _seed

_SERIAL = count()
FIX = os.path.join(os.path.dirname(__file__), 'fixtures', 'media')
CLIP = 'https://files.example/media/clip.mp4'
LOOPS = 'https://loops.video/v/abc123'
LOOPS_FILE = 'https://loops.video/storage/m/abc123.720p.mp4'
WATCH = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'
HQ = 'https://img.youtube.com/vi/dQw4w9WgXcQ/hqdefault.jpg'


def fixture_bytes(name):
    with open(os.path.join(FIX, name), 'rb') as f:
        return f.read()


@pytest.fixture
def env(media_probe_env, monkeypatch):
    """A video post with no picture, and a resizer that copies whatever it is given unless told it fails."""
    resized = []

    def resize(file_id, thumbnail_width, medium_width, directory, toxic_community):
        resized.append((db.session.get(File, file_id).source_url, thumbnail_width, medium_width, directory))
        if media_probe_env.resizer_fails:
            return
        db.session.get(File, file_id).thumbnail_path = 'app/static/media/posts/ab/cd/copy_thumbnail.webp'
        db.session.commit()
    monkeypatch.setattr(media_tasks, 'make_image_sizes_async', resize)
    monkeypatch.setattr(shared_media, 'task_selector', lambda key, **kw: media_probe_env.tasks.append((key, kw)))
    media_probe_env.resized = resized
    media_probe_env.resizer_fails = False
    return media_probe_env


def video_post(env, url=CLIP, **columns):
    post = make_post(env.chan, env.mod, ap_id=f'https://peer.example/post/{next(_SERIAL)}', title='A clip')
    post.type, post.url = POST_TYPE_VIDEO, url
    for name, value in columns.items():
        setattr(post, name, value)
    db.session.commit()
    return post


def reread(post_id):
    db.session.expire_all()
    return db.session.get(Post, post_id)


def files_on_disk():
    return sorted(os.path.join(d, f) for d, _, files in os.walk('app/static') for f in files)


def serve_clip(http_mock, fixture='video_h264.mp4', status=206):
    return http_mock.get(CLIP).respond(status, content=fixture_bytes(fixture), headers={'Content-Type': 'video/mp4'})


# ---------------------------------------------------------------- which posts want one


@pytest.mark.parametrize('url, expected', [
    (WATCH, HQ),
    ('https://youtube.com/shorts/dQw4w9WgXcQ', HQ),
    ('https://m.youtube.com/watch?v=dQw4w9WgXcQ&t=10', HQ),
    ('https://www.youtube.com/watch?v=abc123', None),            # not an 11-character id
    ('https://www.youtube.com/watch?v=dQw4w9WgXc/', None),       # not an id's characters
    ('https://www.youtube.com/playlist?list=PL123', None),
    ('https://notyoutube.example/watch?v=dQw4w9WgXcQ', None),
    ('https://[::1/watch?v=dQw4w9WgXcQ', None),                  # urllib cannot read it
    (None, None),
])
def test_youtube_thumbnail_url(app, url, expected):
    assert youtube_thumbnail_url(Post(url=url)) == expected


def test_a_video_file_or_a_youtube_video_with_no_picture_wants_one(env):
    assert wants_video_thumbnail(video_post(env))
    assert wants_video_thumbnail(video_post(env, url=WATCH))


@pytest.mark.parametrize('columns', [
    {'type': POST_TYPE_LINK},
    {'url': 'https://peertube.example/w/abc'},     # an embedded player, not a file: its peer sends its picture
    {'url': None},
    {'deleted': True},
    {'extensions': {'media': {'status': 'ready'}}},  # an upload: probe_media makes its thumbnail
])
def test_what_does_not_want_one(env, columns):
    assert not wants_video_thumbnail(video_post(env, **columns))


def with_picture(env, url=CLIP, **picture_columns):
    picture = File(**{'source_url': 'https://peer.example/picture.jpg', **picture_columns})
    db.session.add(picture)
    return video_post(env, url=url, image=picture)


def test_what_each_post_needs(env):
    assert video_thumbnail_kind(video_post(env)) == NEW
    assert video_thumbnail_kind(with_picture(env, url='https://peertube.example/w/abc')) == COPY   # its peer's picture
    assert video_thumbnail_kind(with_picture(env, url=LOOPS, source_url=LOOPS_FILE)) == FRAME   # the video itself


@pytest.mark.parametrize('picture_columns', [
    {'thumbnail_path': 'app/static/media/posts/ab/cd/copied_thumbnail.webp'},   # copied already
    {'local_copy_failed': True},   # the resizer could not copy it: not tried again
    {'source_url': '/static/media/posts/ab/cd/ours.jpg'},   # not a peer's
    {'source_url': None},
])
def test_a_picture_of_its_own_needs_nothing(env, picture_columns):
    assert not wants_video_thumbnail(with_picture(env, **picture_columns))


def test_a_post_that_wants_one_is_queued(env):
    post = video_post(env)
    queue_video_thumbnail(post)
    assert env.tasks == [('video_thumbnail', {'post_id': post.id})]


def test_nothing_is_queued_for_a_post_that_does_not_want_one(env):
    queue_video_thumbnail(video_post(env, url='https://peertube.example/w/abc'))
    assert env.tasks == []


def test_nothing_is_queued_while_remote_images_are_not_copied(env):
    set_setting('cache_remote_images_locally', False)
    queue_video_thumbnail(video_post(env))
    assert env.tasks == []


# ---------------------------------------------------------------- a YouTube video


def test_a_youtube_video_gets_its_thumbnail_copied_at_an_uploads_sizes(env):
    post = video_post(env, url=WATCH)
    assert video_thumbnail(False, post.id) is True
    post = reread(post.id)
    assert post.image.source_url == HQ and post.image.thumbnail_path
    assert env.resized == [(HQ, 512, 1200, 'posts')]


def test_a_thumbnail_the_resizer_could_not_copy_is_not_kept(env):
    env.resizer_fails = True
    post = video_post(env, url=WATCH)
    assert video_thumbnail(False, post.id) is False
    assert reread(post.id).image is None
    assert db.session.execute(select(File).where(File.source_url == HQ)).first() is None


def test_a_resizer_that_raises_leaves_the_post_as_it_was(env, monkeypatch):
    def broken(*args):
        raise OSError('cannot identify image file')
    monkeypatch.setattr(media_tasks, 'make_image_sizes_async', broken)
    post = video_post(env, url=WATCH)
    assert video_thumbnail(False, post.id) is False
    assert reread(post.id).image is None
    assert db.session.execute(select(File).where(File.source_url == HQ)).first() is None


def test_a_picture_that_arrived_meanwhile_is_kept_and_ours_dropped(env, monkeypatch):
    post = video_post(env, url=WATCH)
    theirs = File(source_url='https://peer.example/their-picture.jpg')
    db.session.add(theirs)
    db.session.commit()
    theirs_id, post_id = theirs.id, post.id

    def resize_while_an_update_lands(file_id, *args):
        db.session.get(File, file_id).thumbnail_path = 'app/static/media/posts/ab/cd/copy_thumbnail.webp'
        db.session.get(Post, post_id).image_id = theirs_id
        db.session.commit()
    monkeypatch.setattr(media_tasks, 'make_image_sizes_async', resize_while_an_update_lands)
    assert video_thumbnail(False, post_id) is False
    assert reread(post_id).image_id == theirs_id
    assert db.session.execute(select(File).where(File.source_url == HQ)).first() is None


@pytest.mark.parametrize('columns', [{'deleted': True}, {'type': POST_TYPE_LINK}])
def test_a_post_that_no_longer_wants_one_is_left_alone(env, columns):
    post = video_post(env, url=WATCH, **columns)
    assert video_thumbnail(False, post.id) is False
    assert env.resized == []


def test_a_post_that_is_gone_is_left_alone(env):
    assert video_thumbnail(False, 2 ** 31 - 1) is False


def test_a_task_that_fails_rolls_back_and_raises(env, monkeypatch):
    def refuse(*args):
        raise RuntimeError('the database went away')
    monkeypatch.setattr(media_tasks, 'youtube_thumbnail_url', refuse)
    post = video_post(env, url=WATCH)
    with pytest.raises(RuntimeError):
        video_thumbnail(False, post.id)


# ---------------------------------------------------------------- a video file


def test_a_video_file_gets_a_frame_of_its_head(env, http_mock):
    route = serve_clip(http_mock)
    post = video_post(env)
    assert video_thumbnail(False, post.id) is True
    assert route.calls.last.request.headers['Range'] == f'bytes=0-{media_tasks.MEDIA_MAX_BYTES - 1}'
    post = reread(post.id)
    picture = post.image
    assert picture.file_name and picture.width and picture.height
    local = 'app/static/media/posts/' + picture.source_url.split('/static/media/posts/')[1]
    assert files_on_disk() == [local]   # the frame kept, the head and the raw frame gone
    assert env.resized == [(picture.source_url, 512, 1200, 'posts')]


def test_a_peers_video_whose_colour_labels_are_reserved_gets_a_frame(env, http_mock):
    """A Mastodon mp4 labelled with colour values the standard reserves, which ffmpeg 7.1 refuses as it is."""
    serve_clip(http_mock, 'video_reserved_colour.mp4')
    post = video_post(env)
    assert video_thumbnail(False, post.id) is True
    assert reread(post.id).image.width


def test_a_whole_file_answered_with_200_is_read_too(env, http_mock):
    serve_clip(http_mock, status=200)
    assert video_thumbnail(False, video_post(env).id) is True


def test_a_head_that_ends_before_a_tenth_of_the_way_in_gives_its_first_frame(env, http_mock, monkeypatch):
    serve_clip(http_mock)
    real_extract, asked = media_tasks.extract_frame, []

    def ends_early(path, at_s, out_path):
        asked.append(at_s)
        if at_s:
            raise MediaToolError('ffmpeg wrote no image')
        real_extract(path, at_s, out_path)
    monkeypatch.setattr(media_tasks, 'extract_frame', ends_early)
    assert video_thumbnail(False, video_post(env).id) is True
    assert asked[0] > 0 and asked[1] == 0


@pytest.mark.parametrize('fixture', ['not_media.mp4', 'video_mpeg4.mp4'])
def test_what_an_upload_could_not_be_gives_no_picture_and_leaves_nothing(env, http_mock, fixture):
    serve_clip(http_mock, fixture=fixture)
    post = video_post(env)
    assert video_thumbnail(False, post.id) is False
    assert reread(post.id).image is None and files_on_disk() == [] and env.resized == []


def test_a_frame_that_cannot_be_written_leaves_nothing(env, http_mock, monkeypatch):
    serve_clip(http_mock)

    def half_written(img, fp, **kwargs):
        with open(fp, 'wb') as f:
            f.write(b'partial')
        raise OSError(28, 'No space left on device', fp)
    monkeypatch.setattr(media_tasks, 'save_image_without_metadata', half_written)
    post = video_post(env)
    assert video_thumbnail(False, post.id) is False
    assert reread(post.id).image is None and files_on_disk() == []


@pytest.mark.parametrize('answer', [
    {'status_code': 404},
    {'side_effect': httpx.ConnectError('refused')},
])
def test_a_file_that_cannot_be_fetched_gives_no_picture(env, http_mock, answer):
    if 'side_effect' in answer:
        http_mock.get(CLIP).mock(side_effect=answer['side_effect'])
    else:
        http_mock.get(CLIP).respond(answer['status_code'])
    post = video_post(env)
    assert video_thumbnail(False, post.id) is False
    assert reread(post.id).image is None and files_on_disk() == []


def test_a_file_on_a_host_we_may_not_ask_is_not_fetched(env, http_mock):
    post = video_post(env, url='https://files.local/clip.mp4')
    assert video_thumbnail(False, post.id) is False   # http_mock has no route: a request would fail the test


def test_with_s3_the_frame_goes_to_the_bucket(env, media_probe_s3, http_mock):
    serve_clip(http_mock)
    post = video_post(env)
    assert video_thumbnail(False, post.id) is True
    picture = reread(post.id).image
    assert picture.source_url.startswith('https://cdn.probeland.test/posts/')
    assert files_on_disk() == []


def test_a_frame_the_bucket_refuses_gives_no_picture_and_leaves_nothing(env, http_mock, monkeypatch):
    serve_clip(http_mock)

    def refuse(*args):
        raise OSError('the bucket went away')
    monkeypatch.setattr(media_tasks, 'store_files_in_s3', lambda: True)
    monkeypatch.setattr(media_tasks, 'upload_file_to_s3', refuse)
    post = video_post(env)
    assert video_thumbnail(False, post.id) is False
    assert reread(post.id).image is None and files_on_disk() == []


def serve_ranges(http_mock, fixture, tail_answer=None):
    """CLIP as a server that honours Range answers it; `tail_answer`, when given, answers every request after the
    first instead."""
    data, calls = fixture_bytes(fixture), []

    def answer(request):
        calls.append(request.headers['Range'])
        if tail_answer is not None and len(calls) > 1:
            return tail_answer(request)
        first, last = re.fullmatch(r'bytes=(\d+)-(\d+)', request.headers['Range']).groups()
        last = min(int(last), len(data) - 1)
        return httpx.Response(206, content=data[int(first):last + 1],
                              headers={'Content-Range': f'bytes {first}-{last}/{len(data)}', 'Content-Type': 'video/mp4'})
    http_mock.get(CLIP).mock(side_effect=answer)
    return data, calls


def test_a_file_with_its_index_at_the_end_gets_its_end_fetched_too(env, http_mock, monkeypatch):
    """video_720p.mp4 keeps its moov at its end, as a file not made for streaming does: the head alone cannot be read."""
    monkeypatch.setattr(media_tasks, 'MEDIA_MAX_BYTES', 12000)
    data, calls = serve_ranges(http_mock, 'video_720p.mp4')
    assert data.find(b'moov') > 12000 and len(data) - 12000 > 12000   # the index is past the head, with a gap between
    post = video_post(env)
    assert video_thumbnail(False, post.id) is True
    assert calls == ['bytes=0-11999', f'bytes={len(data) - 12000}-{len(data) - 1}']
    assert reread(post.id).image is not None


def test_a_head_that_was_the_whole_file_is_not_fetched_again(env, http_mock):
    _, calls = serve_ranges(http_mock, 'not_media.mp4')
    assert video_thumbnail(False, video_post(env).id) is False
    assert len(calls) == 1 and files_on_disk() == []


@pytest.mark.parametrize('tail_answer', [
    lambda request: httpx.Response(200, content=b'the whole file again'),   # Range ignored: not the part asked for
    lambda request: httpx.Response(206, content=b'x', headers={'Content-Range': 'bytes 0-0/26072'}),   # another part
    lambda request: (_ for _ in ()).throw(httpx.ConnectError('refused')),
])
def test_an_end_that_cannot_be_had_gives_no_picture(env, http_mock, monkeypatch, tail_answer):
    monkeypatch.setattr(media_tasks, 'MEDIA_MAX_BYTES', 12000)
    _, calls = serve_ranges(http_mock, 'video_720p.mp4', tail_answer)
    post = video_post(env)
    assert video_thumbnail(False, post.id) is False
    assert len(calls) == 2 and reread(post.id).image is None and files_on_disk() == []


def test_a_length_no_file_has_fetches_no_end(env, http_mock, monkeypatch):
    """A peer's Content-Range total of more than 18 digits would fail to parse or to be sought: the head is all there
    is, and the post simply gets no picture."""
    monkeypatch.setattr(media_tasks, 'MEDIA_MAX_BYTES', 12000)
    data, calls = fixture_bytes('video_720p.mp4'), []

    def answer(request):
        calls.append(request.headers['Range'])
        return httpx.Response(206, content=data[:12000],
                              headers={'Content-Range': f'bytes 0-11999/{"9" * 5000}', 'Content-Type': 'video/mp4'})
    http_mock.get(CLIP).mock(side_effect=answer)
    post = video_post(env)
    assert video_thumbnail(False, post.id) is False
    assert calls == ['bytes=0-11999'] and reread(post.id).image is None and files_on_disk() == []


# ---------------------------------------------------------------- a peer's picture, and a Loops video file


def test_a_peers_picture_is_copied_at_a_videos_sizes(env):
    post = with_picture(env, url='https://peertube.example/w/abc')
    assert video_thumbnail(False, post.id) is True
    assert reread(post.id).image.thumbnail_path
    assert env.resized == [('https://peer.example/picture.jpg', 512, 1200, 'posts')]


def test_a_peers_picture_the_resizer_could_not_copy_stays_as_it_was(env):
    env.resizer_fails = True
    post = with_picture(env, url='https://peertube.example/w/abc')
    assert video_thumbnail(False, post.id) is False
    image = reread(post.id).image
    assert image.source_url == 'https://peer.example/picture.jpg' and not image.thumbnail_path


def serve_loops(http_mock, fixture='video_h264.mp4'):
    return http_mock.get(LOOPS_FILE).respond(206, content=fixture_bytes(fixture), headers={'Content-Type': 'video/mp4'})


def test_a_loops_video_file_gets_a_frame_for_its_thumbnail_and_still_plays(env, http_mock):
    serve_loops(http_mock)
    post = with_picture(env, url=LOOPS, source_url=LOOPS_FILE)
    assert video_thumbnail(False, post.id) is True
    image = reread(post.id).image
    assert image.source_url == LOOPS_FILE   # what the player plays
    assert image.thumbnail_written_by_us and max(image.thumbnail_width, image.thumbnail_height) <= 512
    assert files_on_disk() == [image.thumbnail_path] and image.thumbnail_url().endswith(image.thumbnail_path[len('app'):])
    assert env.resized == []


def test_a_loops_frame_in_s3_is_the_buckets(env, media_probe_s3, http_mock):
    serve_loops(http_mock)
    post = with_picture(env, url=LOOPS, source_url=LOOPS_FILE)
    assert video_thumbnail(False, post.id) is True
    image = reread(post.id).image
    assert image.thumbnail_path.startswith('https://cdn.probeland.test/posts/') and files_on_disk() == []
    assert image.thumbnail_url() == image.thumbnail_path


def test_a_loops_file_with_no_frame_is_marked_and_not_tried_again(env, http_mock):
    serve_loops(http_mock, fixture='not_media.mp4')
    post = with_picture(env, url=LOOPS, source_url=LOOPS_FILE)
    assert video_thumbnail(False, post.id) is False
    image = reread(post.id).image
    assert image.local_copy_failed and not image.thumbnail_path and files_on_disk() == []
    assert not wants_video_thumbnail(reread(post.id))


# ---------------------------------------------------------------- the backfill command


def test_the_command_gives_each_video_post_without_a_picture_one(env, http_mock):
    serve_clip(http_mock)
    first = video_post(env, url=WATCH)
    second = video_post(env)
    video_post(env, url='https://peertube.example/w/abc')   # counted, but has nothing to fetch
    third = with_picture(env, url='https://peertube.example/w/def')   # a peer's picture, copied
    with_picture(env, thumbnail_path='app/static/media/posts/ab/cd/copied_thumbnail.webp')   # not counted
    cli.register(env.app)   # pyfedi.py registers the commands; the test app has none
    result = env.app.test_cli_runner().invoke(args=['video-thumbnails'])
    assert result.exit_code == 0, result.output
    assert '3 of 4 video posts got a picture of their own.' in result.output
    assert reread(first.id).image is not None and reread(second.id).image is not None
    assert reread(third.id).image.thumbnail_path


def test_the_command_goes_on_past_a_post_it_could_not_handle(env, monkeypatch):
    video_post(env, url=WATCH)
    second = video_post(env, url=WATCH)

    def task(send_async, post_id):
        if post_id == second.id:   # newest first
            raise RuntimeError('boom')
        return True
    monkeypatch.setattr(media_tasks, 'video_thumbnail', task)
    cli.register(env.app)   # pyfedi.py registers the commands; the test app has none
    result = env.app.test_cli_runner().invoke(args=['video-thumbnails'])
    assert result.exit_code == 0, result.output
    assert f"Post {second.id}: no picture: RuntimeError('boom')" in result.output
    assert '1 of 2 video posts got a picture of their own.' in result.output


def test_the_command_fetches_nothing_while_remote_images_are_not_copied(env):
    set_setting('cache_remote_images_locally', False)
    post = video_post(env, url=WATCH)
    cli.register(env.app)   # pyfedi.py registers the commands; the test app has none
    result = env.app.test_cli_runner().invoke(args=['video-thumbnails'])
    assert 'nothing is fetched' in result.output
    assert reread(post.id).image is None and env.resized == []


# ---------------------------------------------------------------- where it is queued


@pytest.fixture
def queued(monkeypatch):
    calls = []
    monkeypatch.setattr(activitypub_util, 'queue_video_thumbnail', lambda post: calls.append(post.id))
    monkeypatch.setattr(post_module, 'queue_video_thumbnail', lambda post: calls.append(post.id))
    return calls


@pytest.fixture
def peer(app, db_session, site):
    instance = make_instance('peer.example')
    make_user(instance, 'community_owner')
    community = make_community(host='peer.example')
    community.ap_fetched_at = utcnow()
    author = make_user(instance, 'clipper')
    author.ap_profile_id = author.ap_public_url = 'https://peer.example/u/clipper'
    make_community_member(author, community)
    db.session.commit()
    return community, author


def _create(obj):
    return {'id': obj['id'] + '/create', 'type': 'Create', 'to': ['https://www.w3.org/ns/activitystreams#Public'],
            'object': {'attributedTo': 'https://peer.example/u/clipper', 'cc': [],
                       'to': ['https://www.w3.org/ns/activitystreams#Public'], 'published': '2026-01-01T00:00:00Z',
                       **obj}}


def test_a_post_from_a_peer_is_queued_once_it_is_made(peer, queued, http_mock):
    community, author = peer
    http_mock.head(CLIP).respond(200, headers={'Content-Type': 'video/mp4'})   # is_image_url asks what it is
    post = create_post(False, community, _create({'id': 'https://peer.example/p/1', 'type': 'Page', 'name': 'A clip',
                                                  'attachment': [{'type': 'Link', 'href': CLIP}]}), author)
    assert post.type == POST_TYPE_VIDEO and queued == [post.id]


def test_a_post_from_a_peer_that_is_not_made_queues_nothing(peer, queued):
    community, author = peer
    assert create_post(False, community, _create({'id': 'https://peer.example/p/2', 'type': 'Image'}), author) is None
    assert queued == []


def test_a_local_post_is_queued_once_it_is_saved(db_session, queued):
    s = _seed()
    edit_post(_api_input(), s.post, POST_TYPE_LINK, SRC_API, user=s.user, from_scratch=False)
    assert queued == [s.post.id]
