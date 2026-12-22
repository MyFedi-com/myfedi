"""Making the copy of another server's video (spec docs/superpowers/specs/2026-12-22-c2s-video-copies-design.md V4,
V5, V6's room): choosing a fediverse video's file, the onion proxy's guarded fetch, the probe and the transcode, what
is kept and what is remembered, and the task's slots.

The remote servers are an httpx.MockTransport in place of `app.httpx_client`, with `.example` names resolving to a
public address (as tests/test_onion_media_fill.py has them), so the SSRF guard runs its real checks. ffprobe and ffmpeg
are the real tools on the 1 s fixtures in tests/fixtures/media where a test is about the file; a stub where it is
about a probe's answer. Redis is `redis_double`'s fakeredis; free disk space is a stubbed `shutil.disk_usage`."""
import pathlib
import socket
from itertools import count

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app import db, video_copy_fill
from app.constants import POST_TYPE_VIDEO
from app.extensions import celery
from app.models import Post
from app.onion_media_fill import BACKGROUND_SECONDS, DISK_RESERVE, MAX_REQUEUES, QUEUED_SECONDS, REQUEUE_SECONDS
from app.shared.ffmpeg import MediaToolError, run_ffprobe
from app.video_copy import copy_path, is_dead, source_path
from app.video_copy_fill import (HOLD_SECONDS, MAKING_KEY, SLOT_KEY, HostBusy, HostSlot, chosen_file, copy_task,
                                 host_key, make_copy, plays_as_is, queue_copy, usable_dir)
from tests.factories import make_banned_instance, make_community, make_instance, make_post, make_user
from tests.test_onion_media_fill import GIB, Remote, _real_getaddrinfo, free_disk, moved

MEDIA = pathlib.Path(__file__).parent / 'fixtures' / 'media'
FILE = 'https://files.example/v.mp4'
_SERIAL = count(1)


@pytest.fixture
def web(app, db_session, redis_double, tmp_path, monkeypatch):
    def getaddrinfo(host, *args, **kwargs):
        if isinstance(host, str) and host.endswith('.example'):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))]
        return _real_getaddrinfo(host, *args, **kwargs)

    remote = Remote()
    monkeypatch.setattr(socket, 'getaddrinfo', getaddrinfo)
    monkeypatch.setattr(app, 'debug', False)
    monkeypatch.setitem(app.config, 'VIDEO_COPY_DIR', str(tmp_path))
    monkeypatch.setattr('app.httpx_client', httpx.Client(transport=httpx.MockTransport(remote.handler)))
    free_disk(monkeypatch, 100 * GIB)
    tube = make_instance('tube.example', software='peertube')
    remote.author, remote.group = make_user(tube, 'vfauthor'), make_community('vfgroup')
    remote.dir = tmp_path
    return remote


def post_of(web, url=FILE, federated=False, **columns) -> Post:
    ap_id = url if federated else f'https://tube.example/p/{next(_SERIAL)}'
    post = make_post(web.group, web.author, ap_id, title='a video')
    post.type, post.url, post.instance_id = POST_TYPE_VIDEO, url, web.author.instance_id
    for column, value in columns.items():
        setattr(post, column, value)
    db.session.commit()
    return post


def mp4(name='video_h264.mp4', content_type='video/mp4', **headers):
    return httpx.Response(200, headers={'Content-Type': content_type, **headers}, content=(MEDIA / name).read_bytes())


def leftovers(directory):
    return sorted(path.name for path in directory.iterdir())


def made(web, post, url=None, federated=False, **kwargs):
    return make_copy(post.id, url or post.url, federated, web.dir, **kwargs)


def copied(web, post, content=b'x'):
    """A copy of `post` as one is made: the file, and beside it the url it was made from."""
    copy_path(web.dir, post.id).write_bytes(content)
    source_path(web.dir, post.id).write_text(post.url)
    return copy_path(web.dir, post.id)


def streams(path):
    return {stream['codec_type']: stream for stream in run_ffprobe(str(path))['streams']}


# ------------------------------------------------------------------------------------------- V4: choosing the file


def link(height, href=None, width=None, media_type='video/mp4', **extra):
    entry = {'type': 'Link', 'mediaType': media_type, 'href': href or f'https://files.example/{height}.mp4',
             'height': height, **extra}
    if width is not None:
        entry['width'] = width
    return entry


def test_peertubes_web_videos_come_before_its_playlist():
    obj = {'url': [{'type': 'Link', 'mediaType': 'text/html', 'href': 'https://tube.example/w/1'},
                   {'type': 'Link', 'mediaType': 'application/x-mpegURL', 'href': 'https://files.example/m.m3u8',
                    'tag': [link(480, 'https://files.example/hls-480.mp4'), 'not a link',
                            {'type': 'Infohash', 'name': 'x'}]},
                   link(1080), link(720), link(360), link(240)]}
    assert chosen_file(obj, 480) == ('https://files.example/360.mp4', False)


def test_a_playlists_files_are_taken_only_when_there_is_no_other():
    obj = {'url': [{'type': 'Link', 'mediaType': 'application/x-mpegURL', 'href': 'https://files.example/m.m3u8',
                    'tag': [link(1080), link(720), link(480), link(360)]}, link(480, media_type='video/webm')]}
    assert chosen_file(obj, 480) == ('https://files.example/480.mp4', True)


def test_with_only_larger_files_the_smallest_is_taken():
    assert chosen_file({'url': [link(1080), link(720)]}, 480) == ('https://files.example/720.mp4', False)


def test_the_short_side_counts_when_the_width_is_said():
    portrait = link(854, 'https://files.example/portrait.mp4', width=480)
    assert chosen_file({'url': [link(360), portrait]}, 480) == ('https://files.example/portrait.mp4', False)


def test_a_tie_keeps_the_first_and_a_type_may_carry_parameters():
    obj = {'url': [link(480, 'https://files.example/a.mp4', media_type='Video/MP4; codecs="avc1"'),
                   link(480, 'https://files.example/b.mp4')]}
    assert chosen_file(obj, 480) == ('https://files.example/a.mp4', False)


@pytest.mark.parametrize('obj', [
    {'url': 'https://files.example/v.mp4'},                                  # a bare address says no height
    {'url': [link(480, media_type='video/webm')]},
    {'url': [link(True)], 'x': 1}, {'url': [link(0)]}, {'url': [link('480')]},
    {'url': [link(480, href='javascript:alert(1)')]}, {'url': [{'mediaType': 'video/mp4', 'height': 480}]},
    {'url': [link(480, media_type=None)]}, {'url': [{'type': 'Link', 'tag': 'none'}]}, {}])
def test_no_playable_file_is_none(obj):
    assert chosen_file(obj, 480) is None


def test_a_width_that_is_not_a_whole_number_is_ignored():
    assert chosen_file({'url': [link(480, width='wide')]}, 480) == ('https://files.example/480.mp4', False)


# ---------------------------------------------------------------------------------------------- V4: what plays


def probe(video='h264', width=854, height=480, audio=('aac',), names='mov,mp4,m4a,3gp,3g2,mj2', brand='isom',
          duration='1.0', pix_fmt='yuv420p', profile='High', before=()):
    """ffprobe's answer for a file of one video stream (after the streams `before`) and the `audio` streams."""
    streams = [{**stream, 'index': index} for index, stream in enumerate(before)]
    streams.append({'index': len(streams), 'codec_type': 'video', 'codec_name': video, 'width': width,
                    'height': height, 'pix_fmt': pix_fmt, 'profile': profile})
    streams += [{'index': len(streams) + n, 'codec_type': 'audio', 'codec_name': codec} for n, codec in enumerate(audio)]
    return {'streams': streams, 'format': {'format_name': names, 'tags': {'major_brand': brand}, 'duration': duration}}


COVER = {'codec_type': 'video', 'codec_name': 'mjpeg', 'width': 64, 'height': 64, 'disposition': {'attached_pic': 1}}
SECOND = {'codec_type': 'video', 'codec_name': 'h264', 'width': 854, 'height': 480, 'pix_fmt': 'yuv420p',
          'profile': 'High'}


@pytest.mark.parametrize('answer, kept', [
    (probe(), True), (probe(audio=()), True), (probe(width=480, height=854), True),
    (probe(audio=('aac', 'opus')), False), (probe(video='hevc'), False), (probe(brand='qt  '), False),
    (probe(names='matroska,webm'), False), (probe(width=1280, height=720), False), (probe(brand=None), True),
    ({**probe(), 'format': 'odd'}, False),
    *[(probe(profile=profile), True) for profile in ('Constrained Baseline', 'Baseline', 'Main')],
    (probe(profile='High 10'), False), (probe(profile='High 4:4:4 Predictive'), False), (probe(profile=None), False),
    (probe(pix_fmt='yuv444p'), False), (probe(pix_fmt='yuv420p10le'), False), (probe(pix_fmt=None), False),
    (probe(before=[COVER]), False), (probe(before=[SECOND]), False)])
def test_only_one_h264_yuv420p_video_up_to_high_with_aac_or_no_sound_in_mp4_at_most_480_is_kept(answer, kept):
    assert plays_as_is(answer, 480) is kept


@pytest.mark.parametrize('answer', [
    None, {'streams': 'x'}, {'streams': [5]},
    {'streams': [{'codec_type': 'video', 'codec_name': 'png', 'width': 64, 'height': 64,
                  'disposition': {'attached_pic': 1}}]},
    {'streams': [{'codec_type': 'video', 'codec_name': 'h264', 'width': 0, 'height': 64}]}])
def test_a_probe_without_a_video_is_refused(answer):
    with pytest.raises(MediaToolError):
        plays_as_is(answer, 480)


# ------------------------------------------------------------------------------------- V4: making it, real files


def test_a_file_that_plays_as_it_is_is_kept_byte_for_byte(web):
    post = post_of(web)
    web.routes[FILE] = mp4()
    path = made(web, post)
    assert path == copy_path(web.dir, post.id) and path.read_bytes() == (MEDIA / 'video_h264.mp4').read_bytes()
    assert leftovers(web.dir) == [f'{post.id}.mp4', f'{post.id}.src']
    assert source_path(web.dir, post.id).read_text() == FILE   # the url it was made from


def test_a_larger_file_is_transcoded_to_480p_with_its_index_first(web):
    post = post_of(web)
    web.routes[FILE] = mp4('video_720p.mp4')
    path = made(web, post)
    found = streams(path)
    assert (found['video']['codec_name'], found['video']['width'], found['video']['height']) == ('h264', 854, 480)
    assert (found['video']['pix_fmt'], found['video']['profile']) == ('yuv420p', 'Main')   # plays everywhere
    assert found['audio']['codec_name'] == 'aac'
    body = path.read_bytes()
    assert body.index(b'moov') < body.index(b'mdat')
    assert leftovers(web.dir) == [f'{post.id}.mp4', f'{post.id}.src']


@pytest.mark.parametrize('name, content_type', [('video_vp9.webm', 'video/webm'), ('video_mpeg4.mp4', 'video/mp4')])
def test_another_codec_is_transcoded_at_its_own_size_never_enlarged(web, name, content_type):
    post = post_of(web, url=f'https://files.example/{name}')
    web.routes[post.url] = mp4(name, content_type)
    found = streams(made(web, post))
    assert (found['video']['codec_name'], found['video']['width'], found['video']['height']) == ('h264', 64, 64)
    assert (found['video']['pix_fmt'], found['video']['profile']) == ('yuv420p', 'Main')   # vp9's is gbrp


def test_a_portrait_video_of_480_wide_plays_as_it_is(web):
    post = post_of(web)
    web.routes[FILE] = mp4('video_portrait.mp4')
    assert made(web, post).read_bytes() == (MEDIA / 'video_portrait.mp4').read_bytes()


def test_a_fediverse_videos_file_is_the_one_its_object_names(web, monkeypatch):
    post = post_of(web, url='https://tube.example/videos/watch/1', federated=True)
    asked = []
    monkeypatch.setattr(video_copy_fill, 'fetch_object_capped', lambda uri: asked.append(uri) or (
        {'url': [link(720, 'https://cdn.example/720.mp4'), link(360, 'https://cdn.example/360.mp4')]}, None))
    web.routes['https://cdn.example/360.mp4'] = mp4()
    assert made(web, post, federated=True).read_bytes() == (MEDIA / 'video_h264.mp4').read_bytes()
    assert asked == [post.url] and web.urls() == ['https://cdn.example/360.mp4']


def hls_object(**extra):
    return {'url': [{'type': 'Link', 'mediaType': 'application/x-mpegURL', 'href': 'https://cdn.example/m.m3u8',
                     'tag': [link(360, 'https://cdn.example/hls-360.mp4', **extra)]}]}


def test_a_playlist_file_with_sound_is_kept(web, monkeypatch):
    post = post_of(web, url='https://tube.example/videos/watch/5', federated=True)
    monkeypatch.setattr(video_copy_fill, 'fetch_object_capped', lambda uri: (hls_object(), None))
    web.routes['https://cdn.example/hls-360.mp4'] = mp4()   # H.264 and AAC
    assert made(web, post, federated=True).read_bytes() == (MEDIA / 'video_h264.mp4').read_bytes()


def test_a_playlist_file_without_sound_is_refused_never_kept_silent(web, monkeypatch):
    post = post_of(web, url='https://tube.example/videos/watch/6', federated=True)
    monkeypatch.setattr(video_copy_fill, 'fetch_object_capped', lambda uri: (hls_object(), None))
    web.routes['https://cdn.example/hls-360.mp4'] = mp4('video_portrait.mp4')   # H.264, no sound
    refused(web, post, federated=True)


def test_a_web_video_without_sound_is_kept_as_it_is(web, monkeypatch):
    """Only a playlist's file has its sound elsewhere: a whole file without any is silent as its author made it."""
    post = post_of(web, url='https://tube.example/videos/watch/7', federated=True)
    monkeypatch.setattr(video_copy_fill, 'fetch_object_capped',
                        lambda uri: ({'url': [link(854, 'https://cdn.example/p.mp4', width=480)]}, None))
    web.routes['https://cdn.example/p.mp4'] = mp4('video_portrait.mp4')
    assert made(web, post, federated=True).read_bytes() == (MEDIA / 'video_portrait.mp4').read_bytes()


def test_a_redirect_is_followed_with_every_hop_checked(web):
    post = post_of(web)
    web.routes[FILE] = moved('https://cdn.example/v.mp4')
    web.routes['https://cdn.example/v.mp4'] = mp4()
    assert made(web, post) is not None
    assert web.urls() == [FILE, 'https://cdn.example/v.mp4']
    assert all('cookie' not in request.headers and 'referer' not in request.headers for request in web.seen)


# ------------------------------------------------------------------------------------------- V5: refused or failed


def refused(web, post, **kwargs):
    assert made(web, post, **kwargs) is None
    assert is_dead(post.id)
    assert leftovers(web.dir) == []


def test_a_missing_file_is_remembered_for_an_hour(web):
    post = post_of(web)
    refused(web, post)   # the mock answers 404


@pytest.mark.parametrize('response', [
    httpx.Response(200, headers={'Content-Type': 'text/html'}, content=b'<html>'),
    httpx.Response(200, headers={'Content-Type': 'audio/mpeg'}, content=b'x'),
    httpx.Response(200, headers={'Content-Type': 'video/mp4', 'Content-Encoding': 'gzip'}, content=b'x'),
    httpx.Response(200, headers={'Content-Type': 'video/mp4', 'Content-Length': '1001'}, content=b'')])
def test_an_answer_that_is_no_video_or_too_large_is_refused(web, app, monkeypatch, response):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_MAX_BYTES', 1000)
    post = post_of(web)
    web.routes[FILE] = response
    refused(web, post)


def test_a_body_past_the_cap_stops_being_read(web, app, monkeypatch):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_MAX_BYTES', 1000)
    post = post_of(web)
    chunks = []

    def body():
        for _ in range(100):
            chunks.append(1)
            yield b'x' * 600
    web.routes[FILE] = httpx.Response(200, headers={'Content-Type': 'video/mp4'}, content=body())
    refused(web, post)
    assert len(chunks) == 2


def test_a_file_that_is_no_video_is_refused(web):
    post = post_of(web)
    web.routes[FILE] = mp4('not_media.mp4')
    refused(web, post)


def test_a_host_this_server_may_not_reach_is_never_asked(web):
    post = post_of(web, url='https://files.example/a.mp4')
    web.routes[post.url] = moved('http://127.0.0.1/v.mp4')
    refused(web, post)
    assert web.urls() == [post.url]


def test_a_banned_server_is_never_asked(web):
    make_banned_instance('files.example')
    post = post_of(web)
    web.routes[FILE] = mp4()
    refused(web, post)
    assert web.urls() == []


@pytest.mark.parametrize('answer', [(None, 'the object fetch returned HTTP 404'), ({'url': []}, None)])
def test_a_fediverse_video_whose_object_names_no_file_is_refused(web, monkeypatch, answer):
    post = post_of(web, url='https://tube.example/videos/watch/2', federated=True)
    monkeypatch.setattr(video_copy_fill, 'fetch_object_capped', lambda uri: answer)
    refused(web, post, federated=True)


def test_a_fediverse_video_on_a_banned_server_is_not_fetched(web, monkeypatch):
    make_banned_instance('tube.example')
    post = post_of(web, url='https://tube.example/videos/watch/3', federated=True)
    monkeypatch.setattr(video_copy_fill, 'fetch_object_capped', lambda uri: pytest.fail('fetched'))
    refused(web, post, federated=True)


def test_no_time_left_after_the_object_is_refused(web, monkeypatch):
    post = post_of(web, url='https://tube.example/videos/watch/4', federated=True)
    clock = iter([0.0, BACKGROUND_SECONDS + 1.0])
    monkeypatch.setattr(video_copy_fill, 'monotonic', lambda: next(clock))
    monkeypatch.setattr(video_copy_fill, 'fetch_object_capped', lambda uri: ({'url': [link(360)]}, None))
    refused(web, post, federated=True)
    assert web.urls() == []


def stub_tools(monkeypatch, answers, write=b'x', options=None):
    """ffprobe answers each of `answers` in turn; the transcode writes `write` and records its arguments (its options
    in `options`, when given)."""
    answers, calls = iter(answers), []
    monkeypatch.setattr(video_copy_fill, 'run_ffprobe', lambda path: next(answers))

    def transcode(source, out, side, portrait, timeout_s, **kwargs):
        calls.append((side, portrait, timeout_s))
        if options is not None:
            options.append(kwargs)
        pathlib.Path(out).write_bytes(write)
    monkeypatch.setattr(video_copy_fill, 'transcode', transcode)
    return calls


@pytest.mark.parametrize('answer, stream', [(probe(video='vp9'), 0), (probe(before=[COVER]), 1),
                                            (probe(before=[SECOND]), 0)])
def test_the_transcode_is_held_to_the_cap_and_takes_the_video_not_its_cover(web, app, monkeypatch, answer, stream):
    """The cap stops ffmpeg (B); a file with cover art is transcoded from its video, one of two videos from the first
    (C)."""
    post = post_of(web)
    web.routes[FILE] = mp4()
    options = []
    stub_tools(monkeypatch, [answer, probe()], options=options)
    assert made(web, post).read_bytes() == b'x'
    assert options == [{'max_bytes': app.config['VIDEO_COPY_MAX_BYTES'], 'video_stream': stream}]


def test_a_stream_without_a_plain_index_is_the_first_video(web, monkeypatch):
    post = post_of(web)
    web.routes[FILE] = mp4()
    options, answer = [], probe(video='vp9')
    answer['streams'][0]['index'] = 'x'
    stub_tools(monkeypatch, [answer, probe()], options=options)
    made(web, post)
    assert options[0]['video_stream'] is None


def test_the_transcode_is_given_the_short_side_the_orientation_and_the_renditions_time(web, monkeypatch):
    post = post_of(web)
    web.routes[FILE] = mp4()
    calls = stub_tools(monkeypatch, [probe(width=1081, height=1921, duration='61.2'), probe()])
    assert made(web, post).read_bytes() == b'x'
    assert calls == [(480, True, 120 + 62 * 4)]


@pytest.mark.parametrize('duration', ['nan', 'inf', '-1', 'x', None])
def test_a_length_the_probe_does_not_say_plainly_gets_the_shortest_time(web, monkeypatch, duration):
    post = post_of(web)
    web.routes[FILE] = mp4()
    calls = stub_tools(monkeypatch, [probe(video='vp9', width=359, height=359, duration=duration), probe()])
    made(web, post)
    assert calls == [(358, False, 120)]   # an odd side is made even


def test_a_probe_without_a_format_gets_the_shortest_time(web, monkeypatch):
    post = post_of(web)
    web.routes[FILE] = mp4()
    no_format = probe(video='vp9', width=64, height=64)
    del no_format['format']
    calls = stub_tools(monkeypatch, [no_format, probe()])
    made(web, post)
    assert calls == [(64, False, 120)]


@pytest.mark.parametrize('answers, write', [
    ([probe(video='vp9', width=1, height=1)], b'x'),        # too small to transcode
    ([probe(video='vp9'), probe(video='vp9')], b'x'),       # the transcode is not H.264
    ([probe(video='vp9'), probe(pix_fmt='yuv444p')], b'x'),   # nor in yuv420p
    ([probe(video='vp9'), probe()], b'x' * 1001)])          # the transcode is over the cap
def test_a_transcode_that_does_not_give_a_copy_is_refused(web, app, monkeypatch, answers, write):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_MAX_BYTES', 1000)
    post = post_of(web)
    web.routes[FILE] = httpx.Response(200, headers={'Content-Type': 'video/mp4'}, content=b'v')
    stub_tools(monkeypatch, answers, write)
    refused(web, post)


# --------------------------------------------------------------------------------- not the post's fault: not dead


def test_a_disk_under_its_reserve_makes_no_copy_and_remembers_nothing(web, monkeypatch, caplog):
    post = post_of(web)
    web.routes[FILE] = mp4()
    free_disk(monkeypatch, DISK_RESERVE - 1)
    assert made(web, post) is None
    assert not is_dead(post.id) and web.urls() == [] and leftovers(web.dir) == []
    assert f'could not store the copy of post {post.id}: NoRoom' in caplog.text


def test_a_post_changed_meanwhile_keeps_nothing_and_remembers_nothing(web, caplog):
    post = post_of(web)
    web.routes['https://files.example/old.mp4'] = mp4()
    assert made(web, post, url='https://files.example/old.mp4') is None
    assert not is_dead(post.id) and leftovers(web.dir) == []
    assert f'post {post.id} changed while its copy was made' in caplog.text


class Hosts(HostSlot):
    """A HostSlot that records the hosts' slots it holds, at each fetch."""

    def __init__(self, client):
        super().__init__(client)
        self.taken = []

    def take(self, url):
        super().take(url)
        self.taken.append(self.held[0])


def test_each_fetch_holds_the_slot_of_its_own_host_given_back_once_the_fetching_is_over(web, redis_double,
                                                                                       monkeypatch):
    """E: the object's host for the object, then the host of the file it names, not the post's url's alone."""
    post = post_of(web, url='https://tube.example/videos/watch/1', federated=True)
    monkeypatch.setattr(video_copy_fill, 'fetch_object_capped', lambda url: (
        held.append(redis_double.keys('video_copy:host:*')) or ({'url': [link(360, 'https://cdn.example/360.mp4')]},
                                                                None)))
    web.routes['https://cdn.example/360.mp4'] = mp4()
    held, hosts = [], Hosts(redis_double)
    real = video_copy_fill._playable
    monkeypatch.setattr(video_copy_fill, '_playable', lambda *args: held.append(
        redis_double.keys('video_copy:host:*')) or real(*args))
    assert made(web, post, federated=True, host=hosts) is not None
    assert hosts.taken == [host_key(post.url), host_key('https://cdn.example/360.mp4')]
    assert held == [[host_key(post.url)], []] and hosts.held is None


def test_two_fetches_from_one_host_keep_its_slot(web, redis_double, monkeypatch):
    post = post_of(web, url='https://tube.example/videos/watch/2', federated=True)
    monkeypatch.setattr(video_copy_fill, 'fetch_object_capped', lambda url: (
        {'url': [link(360, 'https://tube.example/360.mp4')]}, None))
    web.routes['https://tube.example/360.mp4'] = mp4()
    hosts = Hosts(redis_double)
    assert made(web, post, federated=True, host=hosts) is not None
    assert hosts.taken == [host_key(post.url)] * 2


@pytest.mark.parametrize('busy', ['https://tube.example/videos/watch/3', 'https://cdn.example/360.mp4'])
def test_a_host_another_fetch_is_using_is_left_for_later_and_nothing_is_remembered(web, redis_double, monkeypatch,
                                                                                  busy):
    post = post_of(web, url='https://tube.example/videos/watch/3', federated=True)
    monkeypatch.setattr(video_copy_fill, 'fetch_object_capped', lambda url: (
        {'url': [link(360, 'https://cdn.example/360.mp4')]}, None))
    web.routes['https://cdn.example/360.mp4'] = mp4()
    redis_double.set(host_key(busy), 'other')
    with pytest.raises(HostBusy):
        made(web, post, federated=True)
    assert web.urls() == [] and not is_dead(post.id) and leftovers(web.dir) == []
    assert redis_double.keys('video_copy:host:*') == [host_key(busy)]


def test_a_temporary_file_that_cannot_be_removed_is_left_quietly(web, monkeypatch):
    post = post_of(web)
    def unlink(self, missing_ok=False):
        raise OSError('read-only')
    monkeypatch.setattr(pathlib.Path, 'unlink', unlink)
    assert made(web, post) is None   # a 404, and the temporary file's removal fails without an error


# ------------------------------------------------------------------------------------------------------ the task


@pytest.fixture
def requeued(monkeypatch):
    calls = []
    monkeypatch.setattr(copy_task, 'apply_async', lambda args, countdown: calls.append((args, countdown)))
    return calls


def test_the_task_makes_the_copy_and_gives_every_slot_back(web, redis_double, requeued):
    post = post_of(web)
    web.routes[FILE] = mp4()
    copy_task(post.id)
    assert copy_path(web.dir, post.id).exists() and requeued == []
    assert redis_double.keys('video_copy:*') == []


def test_the_hosts_slot_is_given_back_once_the_fetch_is_over(web, redis_double, monkeypatch):
    post = post_of(web)
    web.routes[FILE] = mp4()
    held = []
    real = video_copy_fill._playable
    monkeypatch.setattr(video_copy_fill, '_playable', lambda *args: held.append(
        sorted(redis_double.keys('video_copy:*'))) or real(*args))
    copy_task(post.id)
    assert held == [sorted([MAKING_KEY.format(post.id), SLOT_KEY.format(0)])]


def test_slots_outlive_the_longest_copy(web, redis_double, monkeypatch):
    post = post_of(web)
    ttls = []
    monkeypatch.setattr(video_copy_fill, 'make_copy', lambda *args, **kwargs: ttls.extend(
        redis_double.ttl(key) for key in redis_double.keys('video_copy:*')))
    copy_task(post.id)
    assert len(ttls) == 2 and all(HOLD_SECONDS - 5 < ttl <= HOLD_SECONDS for ttl in ttls)   # the post's, and a slot
    assert HOLD_SECONDS > BACKGROUND_SECONDS + 3600
    hosts = HostSlot(redis_double)
    hosts.take(FILE)
    assert HOLD_SECONDS - 5 < redis_double.ttl(host_key(FILE)) <= HOLD_SECONDS
    hosts.release()
    hosts.release()   # nothing held: nothing to give back
    assert redis_double.keys('video_copy:*') == []


def test_the_task_skips_a_post_that_is_not_v1_a_copy_already_made_and_a_failed_one(web, requeued):
    gone = post_of(web, url='https://www.youtube.com/watch?v=x')
    ready = post_of(web, url='https://files.example/ready.mp4')
    copied(web, ready)
    failed = post_of(web, url='https://files.example/failed.mp4')
    video_copy_fill.remember_dead(failed.id)
    for post_id in (gone.id, ready.id, failed.id, 2 ** 31 - 1):
        copy_task(post_id)
    assert web.urls() == [] and requeued == []


def test_a_copy_made_from_another_url_is_made_again(web, requeued):
    post = post_of(web)
    copied(web, post, b'old')
    source_path(web.dir, post.id).write_text('https://files.example/old.mp4')
    web.routes[FILE] = mp4()
    copy_task(post.id)
    assert copy_path(web.dir, post.id).read_bytes() == (MEDIA / 'video_h264.mp4').read_bytes()
    assert source_path(web.dir, post.id).read_text() == FILE


@pytest.mark.parametrize('meanwhile', ['made', 'failed'])
def test_a_copy_made_or_failed_while_the_task_waited_for_the_posts_slot_is_not_made_twice(web, redis_double, requeued,
                                                                                         monkeypatch, meanwhile):
    """D: the task that held the post's slot finished between the first look and this task's taking it."""
    post = post_of(web)
    web.routes[FILE] = mp4()
    real = video_copy_fill.take_slot

    def take_slot(key, seconds, client=None):
        if key == MAKING_KEY.format(post.id):
            if meanwhile == 'made':
                copied(web, post)
            else:
                video_copy_fill.remember_dead(post.id)
        return real(key, seconds, client)
    monkeypatch.setattr(video_copy_fill, 'take_slot', take_slot)
    copy_task(post.id)
    assert web.urls() == [] and requeued == [] and redis_double.keys('video_copy:slot:*') == []
    assert redis_double.get(MAKING_KEY.format(post.id)) is None


def test_a_copy_another_task_is_making_is_left_to_it(web, redis_double, requeued):
    post = post_of(web)
    redis_double.set(MAKING_KEY.format(post.id), 'other')
    copy_task(post.id)
    assert web.urls() == [] and requeued == [] and redis_double.get(MAKING_KEY.format(post.id)) == 'other'


@pytest.mark.parametrize('busy', ['slots', 'host'])
def test_with_no_slot_free_the_task_queues_itself_again(web, app, redis_double, requeued, busy):
    post = post_of(web)
    if busy == 'slots':
        for slot in range(app.config['VIDEO_COPY_AT_ONCE']):
            redis_double.set(SLOT_KEY.format(slot), 'other')
    else:
        redis_double.set(host_key(FILE), 'other')
    copy_task(post.id, 3)
    assert requeued == [((post.id, 4), REQUEUE_SECONDS)] and web.urls() == []
    assert 0 < redis_double.ttl(f'video_copy:queued:{post.id}') <= QUEUED_SECONDS
    assert redis_double.get(MAKING_KEY.format(post.id)) is None   # given back
    assert redis_double.get(SLOT_KEY.format(0)) == ('other' if busy == 'slots' else None)


def test_the_number_at_once_is_the_setting(web, app, redis_double, requeued, monkeypatch):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_AT_ONCE', 1)
    redis_double.set(SLOT_KEY.format(0), 'other')
    post = post_of(web)
    copy_task(post.id)
    assert requeued == [((post.id, 1), REQUEUE_SECONDS)]


def test_after_its_last_requeue_the_task_is_dropped(web, app, redis_double, requeued, caplog):
    post = post_of(web)
    for slot in range(app.config['VIDEO_COPY_AT_ONCE']):
        redis_double.set(SLOT_KEY.format(slot), 'other')
    copy_task(post.id, MAX_REQUEUES)
    assert requeued == [] and not is_dead(post.id)
    assert f'post {post.id} was not copied, no slot came free' in caplog.text


def test_a_requeue_the_store_cannot_keep_is_dropped(app, requeued, monkeypatch, caplog):
    class Down:
        def set(self, *args, **kwargs):
            raise RedisConnectionError('down')
    monkeypatch.setattr('app.redis_client', Down())
    with app.app_context():
        video_copy_fill._requeue(5, 0)
    assert requeued == [] and 'the store is unavailable, the copy is dropped' in caplog.text


def test_a_copy_that_fits_is_made_and_the_others_stay(web, app, monkeypatch):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_CAP_BYTES', 100000)
    monkeypatch.setitem(app.config, 'VIDEO_COPY_MAX_BYTES', 20000)
    old = copied(web, post_of(web, url='https://files.example/old.mp4'), b'x' * 80000)   # and 20000 more: at the cap
    post = post_of(web)
    web.routes[FILE] = mp4()
    copy_task(post.id)
    assert copy_path(web.dir, post.id).exists() and old.exists()


def test_a_copy_that_could_never_fit_is_not_started_and_evicts_nothing(web, app, monkeypatch, caplog):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_CAP_BYTES', 1000)
    monkeypatch.setitem(app.config, 'VIDEO_COPY_MAX_BYTES', 1001)
    old = copied(web, post_of(web, url='https://files.example/old.mp4'))
    post = post_of(web)
    web.routes[FILE] = mp4()
    copy_task(post.id)
    assert not copy_path(web.dir, post.id).exists() and not is_dead(post.id) and old.exists()
    assert web.urls() == [] and f'no room for a copy of post {post.id}, not started' in caplog.text


def test_a_directory_that_cannot_be_read_has_no_room(web, monkeypatch):
    monkeypatch.setattr(video_copy_fill, 'copies_total', lambda directory: None)
    post = post_of(web)
    copy_task(post.id)
    assert web.urls() == [] and not is_dead(post.id)


def test_an_eviction_makes_room_for_a_new_copy(web, app, monkeypatch):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_CAP_BYTES', 100000)
    monkeypatch.setitem(app.config, 'VIDEO_COPY_MAX_BYTES', 20000)
    old = copied(web, post_of(web, url='https://files.example/old.mp4'), b'x' * 85000)
    post = post_of(web)
    web.routes[FILE] = mp4()
    copy_task(post.id)
    assert copy_path(web.dir, post.id).exists() and not old.exists()


def test_an_absent_directory_is_warned_of_once_and_never_created(app, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(video_copy_fill, '_absent_logged', False)
    monkeypatch.setitem(app.config, 'VIDEO_COPY_DIR', str(tmp_path / 'locked'))
    with app.app_context():
        assert usable_dir() is None and usable_dir() is None
        copy_task(1)
    assert caplog.text.count('video copy directory unavailable') == 1 and not (tmp_path / 'locked').exists()
    monkeypatch.setitem(app.config, 'VIDEO_COPY_DIR', None)
    with app.app_context():
        assert usable_dir() is None


def test_the_task_goes_to_its_own_queue(app):
    assert copy_task.name == 'app.video_copy_fill.copy_task'
    assert celery.conf.CELERY_ROUTES[copy_task.name] == {'queue': 'video_copies'}


# ------------------------------------------------------------------------------------------------------ queueing


def test_one_task_is_queued_per_post_however_many_ask(app, redis_double, monkeypatch):
    calls = []
    monkeypatch.setattr(copy_task, 'delay', calls.append)
    with app.app_context():
        assert queue_copy(5) and queue_copy(5) and queue_copy(6)
    assert calls == [5, 6]
    assert 0 < redis_double.ttl('video_copy:queued:5') <= QUEUED_SECONDS


def test_nothing_is_queued_when_the_store_cannot_answer(app, monkeypatch, caplog):
    class Down:
        def set(self, *args, **kwargs):
            raise RedisConnectionError('down')
    monkeypatch.setattr('app.redis_client', Down())
    monkeypatch.setattr(copy_task, 'delay', lambda post_id: pytest.fail('queued'))
    with app.app_context():
        assert queue_copy(5) is False
    assert 'the store is unavailable, nothing queued' in caplog.text


def test_the_remote_address_is_never_logged(web, caplog):
    post = post_of(web)
    copy_task(post.id)   # a 404, logged
    assert f'no copy of post {post.id}: Refused' in caplog.text and FILE not in caplog.text
