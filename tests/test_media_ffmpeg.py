"""The app's ffmpeg and ffprobe wrapper (app/shared/ffmpeg.py): its sandboxed commands and their errors, frames, covers
and renditions, and the retry for colour labels the standard reserves. The tests run the real tools on
tests/fixtures/media, or a fake subprocess.run where the command itself is what matters.
"""
import os
import subprocess

import pytest

from app.shared import ffmpeg
from app.shared.ffmpeg import MediaToolError, extract_cover, extract_frame, run_ffprobe, strip_metadata, transcode

FORMATS = 'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,ogg'
FIX = os.path.join(os.path.dirname(__file__), 'fixtures', 'media')


def test_probe_reads_a_real_mp4():
    probe = run_ffprobe(os.path.join(FIX, 'video_h264.mp4'))
    codecs = {s['codec_name'] for s in probe['streams']}
    assert 'h264' in codecs and float(probe['format']['duration']) > 0


def test_probe_of_non_media_raises():
    with pytest.raises(MediaToolError):
        run_ffprobe(os.path.join(FIX, 'not_media.mp4'))


def test_probe_command_is_sandboxed(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(cmd=cmd, **kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout=b'{"streams": [], "format": {}}', stderr=b'')
    monkeypatch.setattr(ffmpeg.subprocess, 'run', fake_run)
    run_ffprobe('/x/y.mp4')
    assert seen['cmd'] == ['ffprobe', '-v', 'error', '-print_format', 'json', '-show_format',
                           '-show_streams', '-protocol_whitelist', 'file',
                           '-format_whitelist', FORMATS, 'file:/x/y.mp4']
    assert seen['timeout'] == 60 and seen['preexec_fn'] is ffmpeg._limit_address_space
    assert seen['stdin'] is subprocess.DEVNULL
    assert seen['env'] == {'PATH': os.environ.get('PATH', '/usr/bin:/bin'),   # none of the app's secrets
                           'MALLOC_ARENA_MAX': '1'}


def test_the_tools_run_without_the_apps_environment(monkeypatch):
    """ffmpeg parses untrusted bytes, so of the app's environment (database URL, S3 keys, the secret key) it gets only
    PATH. It gets one malloc arena because each thread's own would reserve 64 MiB of the 1 GiB address space.
    """
    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout=b'{}', stderr=b'')
    monkeypatch.setattr(ffmpeg.subprocess, 'run', fake_run)
    monkeypatch.setenv('SECRET_KEY', 'not for ffmpeg')
    monkeypatch.delenv('PATH')
    run_ffprobe('/x/y.mp4')
    assert seen['env'] == {'PATH': '/usr/bin:/bin', 'MALLOC_ARENA_MAX': '1'}


def test_ffmpeg_commands_are_sandboxed(monkeypatch, tmp_path):
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append((cmd, kwargs))
        open(cmd[-1][len('file:'):], 'wb').write(b'\xff\xd8')
        return subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b'')
    monkeypatch.setattr(ffmpeg.subprocess, 'run', fake_run)
    extract_frame('/x/y.mp4', 0.5, str(tmp_path / 'f.jpg'))
    extract_cover('/x/y.mp3', str(tmp_path / 'c.jpg'))
    frame, cover = seen
    assert frame[0] == ['ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file',
                        '-format_whitelist', FORMATS, '-threads', '1', '-ss', '0.500', '-i', 'file:/x/y.mp4',
                        '-threads', '1', '-frames:v', '1', '-y', 'file:' + str(tmp_path / 'f.jpg')]
    assert cover[0] == ['ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file',
                        '-format_whitelist', FORMATS, '-threads', '1', '-i', 'file:/x/y.mp3', '-threads', '1',
                        '-an', '-map', '0:v:0', '-frames:v', '1', '-y', 'file:' + str(tmp_path / 'c.jpg')]
    assert all(kw['stdin'] is subprocess.DEVNULL and kw['timeout'] == 60 for _, kw in seen)
    assert all(kw['env'] == {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'MALLOC_ARENA_MAX': '1'}
               for _, kw in seen)


def _playlist(tmp_path, name):
    # A playlist is media for the hls demuxer: the whitelist must refuse it before any segment is read.
    path = tmp_path / name
    path.write_bytes(b'#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nfile:///etc/hostname\n#EXT-X-ENDLIST\n')
    return str(path)


def test_probe_refuses_a_playlist_demuxer(tmp_path):
    with pytest.raises(MediaToolError, match='not on whitelist'):
        run_ffprobe(_playlist(tmp_path, 'evil.m3u8'))


def test_frame_refuses_a_playlist_demuxer(tmp_path):
    with pytest.raises(MediaToolError, match='not on whitelist'):
        extract_frame(_playlist(tmp_path, 'evil.m3u8'), 0, str(tmp_path / 'f.jpg'))


def test_id3_prefixed_playlist_is_refused(tmp_path):
    evil = tmp_path / 'evil.mp3'
    evil.write_bytes(b'ID3\x03\x00\x00\x00\x00\x00\x00#EXTM3U\n#EXTINF:1,\nfile:///etc/hostname\n#EXT-X-ENDLIST\n')
    with pytest.raises(MediaToolError):
        run_ffprobe(str(evil))
    with pytest.raises(MediaToolError):
        extract_frame(str(evil), 0, str(tmp_path / 'f.jpg'))


def test_error_text_hides_local_paths(tmp_path):
    bad = tmp_path / 'secret-name.mp4'
    bad.write_bytes(b'not media at all')
    with pytest.raises(MediaToolError) as caught:
        run_ffprobe(str(bad))
    assert str(tmp_path) not in str(caught.value) and '<file>' in str(caught.value)
    with pytest.raises(MediaToolError) as caught:
        extract_frame(str(bad), 0, str(tmp_path / 'out.jpg'))
    assert str(tmp_path) not in str(caught.value)


def test_frame_past_the_end_raises(tmp_path):
    # Builds of ffmpeg that exit 0 here are covered by the next test.
    with pytest.raises(MediaToolError):
        extract_frame(os.path.join(FIX, 'video_h264.mp4'), 60, str(tmp_path / 'f.jpg'))


def test_empty_output_raises(monkeypatch, tmp_path):
    out = tmp_path / 'f.jpg'
    monkeypatch.setattr(ffmpeg.subprocess, 'run', lambda cmd, **k: (
        out.write_bytes(b''), subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b''))[1])
    with pytest.raises(MediaToolError, match='wrote no image'):
        extract_frame('/x/y.mp4', 0, str(out))


def test_probe_timeout_raises(monkeypatch):
    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 60)
    monkeypatch.setattr(ffmpeg.subprocess, 'run', fake_run)
    with pytest.raises(MediaToolError, match='timed out'):
        run_ffprobe('/x/y.mp4')


def test_probe_bad_json_raises(monkeypatch):
    monkeypatch.setattr(ffmpeg.subprocess, 'run',
                        lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, stdout=b'not json', stderr=b''))
    with pytest.raises(MediaToolError, match='unreadable'):
        run_ffprobe('/x/y.mp4')


def test_tool_missing_raises(monkeypatch):
    def fake_run(cmd, **kwargs):
        raise FileNotFoundError(cmd[0])
    monkeypatch.setattr(ffmpeg.subprocess, 'run', fake_run)
    with pytest.raises(MediaToolError, match='not installed'):
        run_ffprobe('/x/y.mp4')


def test_rlimit_is_set(monkeypatch):
    calls = []
    monkeypatch.setattr(ffmpeg.resource, 'setrlimit', lambda which, lim: calls.append((which, lim)))
    ffmpeg._limit_address_space()
    assert calls == [(ffmpeg.resource.RLIMIT_AS, (1024 * 1024 * 1024, 1024 * 1024 * 1024))]


def test_frame_and_cover_are_written(tmp_path):
    frame, cover = tmp_path / 'f.jpg', tmp_path / 'c.jpg'
    extract_frame(os.path.join(FIX, 'video_h264.mp4'), 0.1, str(frame))
    extract_cover(os.path.join(FIX, 'audio_cover.mp3'), str(cover))
    assert frame.read_bytes()[:2] == b'\xff\xd8' and cover.read_bytes()[:2] == b'\xff\xd8'


def test_frame_of_a_full_size_video_fits_the_address_space_limit(tmp_path):
    """ffmpeg starts one thread per core for the decoder and again for the JPEG encoder, and on a host with many cores
    either could run out of the 1 GiB address space. Ten extractions, so an unlimited side cannot pass by luck.
    """
    clip = tmp_path / 'portrait.mp4'
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=1080x1920:rate=30:duration=1',
                    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-y', str(clip)], check=True, stdin=subprocess.DEVNULL)
    for attempt in range(10):
        frame = tmp_path / f'f{attempt}.jpg'
        extract_frame(str(clip), 0.5, str(frame))
        assert frame.read_bytes()[:2] == b'\xff\xd8'


def test_cover_of_audio_without_picture_raises(tmp_path):
    with pytest.raises(MediaToolError):
        extract_cover(os.path.join(FIX, 'audio.mp3'), str(tmp_path / 'c.jpg'))


RESERVED = os.path.join(FIX, 'video_reserved_colour.mp4')
UNSPECIFIED = ['-bsf:v', 'h264_metadata=colour_primaries=2:transfer_characteristics=2:matrix_coefficients=2']


def test_a_video_whose_colour_labels_are_reserved_still_gives_a_frame_a_cover_and_a_rendition(tmp_path):
    """video_reserved_colour.mp4 labels its primaries, transfer and matrix 3, a value the standard reserves. ffmpeg 7.1
    refuses to decode it as it is ('Invalid color space').
    """
    extract_frame(RESERVED, 0.5, str(tmp_path / 'f.jpg'))
    extract_cover(RESERVED, str(tmp_path / 'c.jpg'))
    transcode(RESERVED, str(tmp_path / 'r.mp4'), 32, False, 60)
    assert all(os.path.getsize(tmp_path / name) for name in ('f.jpg', 'c.jpg', 'r.mp4'))


def _refusing(seen, *answers):
    """A subprocess.run whose answers, in turn, are a return code and stderr; the last answer repeats."""
    def fake_run(cmd, **kwargs):
        seen.append((cmd, kwargs))
        code, stderr = answers[min(len(seen), len(answers)) - 1]
        if code == 0:
            open(cmd[-1][len('file:'):], 'wb').write(b'\xff\xd8')
        return subprocess.CompletedProcess(cmd, code, stdout=b'', stderr=stderr)
    return fake_run


REFUSED = (234, b'[graph -1 input from stream 0:0 @ 0x1] Invalid color space\n')


def test_refused_colour_labels_are_tried_again_as_unspecified(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(ffmpeg.subprocess, 'run', _refusing(seen, REFUSED, (0, b'')))
    extract_frame('/x/y.mp4', 0.5, str(tmp_path / 'f.jpg'))
    first, again = (cmd for cmd, _ in seen)
    assert again == first[:10] + UNSPECIFIED + first[10:]   # after the decoder's thread limit, before -ss and -i
    assert first[10:12] == ['-ss', '0.500'] and UNSPECIFIED[0] not in first


def _clock(monkeypatch, *readings):
    """Make the module's monotonic clock answer these readings in turn."""
    times = iter(readings)
    monkeypatch.setattr(ffmpeg.time, 'monotonic', lambda: next(times))


def test_a_rendition_tried_again_gets_only_the_time_left(monkeypatch, tmp_path):
    """A stream that changes its colour labels late fails late: the retry shares the one time limit."""
    seen = []
    monkeypatch.setattr(ffmpeg.subprocess, 'run', _refusing(seen, REFUSED, (0, b'')))
    _clock(monkeypatch, 1000.0, 1700.0)
    transcode('/x/y.mp4', str(tmp_path / 'r.mp4'), 360, False, 777)
    assert [kw['timeout'] for _, kw in seen] == [777, 77.0]
    assert UNSPECIFIED[1] in seen[1][0] and UNSPECIFIED[1] not in seen[0][0]


def test_a_refusal_that_used_up_the_time_limit_is_not_tried_again(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(ffmpeg.subprocess, 'run', _refusing(seen, REFUSED, (0, b'')))
    _clock(monkeypatch, 1000.0, 1060.0)
    with pytest.raises(ffmpeg.ReservedColourError):
        extract_frame('/x/y.mp4', 0.5, str(tmp_path / 'f.jpg'))
    assert len(seen) == 1


def test_when_the_retry_fails_too_the_first_reason_stands(monkeypatch, tmp_path):
    """A stream that is not H.264: h264_metadata has nothing to rewrite, and the refusal is what went wrong."""
    seen = []
    monkeypatch.setattr(ffmpeg.subprocess, 'run',
                        _refusing(seen, REFUSED, (1, b'Codec vp9 is not supported by the bitstream filter')))
    with pytest.raises(ffmpeg.ReservedColourError, match='Invalid color space'):
        extract_cover('/x/y.webm', str(tmp_path / 'c.jpg'))
    assert len(seen) == 2


def test_any_other_failure_is_not_tried_again(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(ffmpeg.subprocess, 'run', _refusing(seen, (1, b'moov atom not found\n')))
    with pytest.raises(MediaToolError, match='moov atom') as raised:
        extract_frame('/x/y.mp4', 0.5, str(tmp_path / 'f.jpg'))
    assert len(seen) == 1 and type(raised.value) is MediaToolError


def test_a_rendition_for_uploads_has_no_size_limit_and_takes_the_first_video_stream(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(ffmpeg.subprocess, 'run', _refusing(seen, (0, b'')))
    transcode('/x/y.mp4', str(tmp_path / 'r.mp4'), 360, False, 60)
    cmd = seen[0][0]
    assert '-fs' not in cmd and cmd[cmd.index('-map') + 1] == '0:v:0'


def test_a_size_limit_is_one_byte_above_the_most_allowed_and_a_chosen_stream_is_mapped(monkeypatch, tmp_path):
    """So an output that hit the limit is larger than the most allowed, and its caller can refuse it."""
    seen = []
    monkeypatch.setattr(ffmpeg.subprocess, 'run', _refusing(seen, (0, b'')))
    transcode('/x/y.mp4', str(tmp_path / 'r.mp4'), 360, False, 60, max_bytes=1000, video_stream=2)
    cmd = seen[0][0]
    assert cmd[cmd.index('-fs') + 1] == '1001' and cmd.index('-fs') < cmd.index('-y')
    assert cmd[cmd.index('-map') + 1] == '0:2'


def make_media(*arguments):
    """Run ffmpeg to make a test's file."""
    command = ['ffmpeg', '-nostdin', '-v', 'error', *arguments]
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL)  # noqa: S603 - the test's own arguments


POSITION = '+48.8584+002.2945/'
TAGS = {'location': POSITION, 'comment': 'filmed at home', 'title': 'IMG_0001', 'creation_time': '2026-01-02T03:04:05Z'}


def tagged(tmp_path, fixture, *output):
    """A copy of `fixture` that carries TAGS, on the file and on its sound."""
    path = tmp_path / ('tagged' + os.path.splitext(fixture)[1])
    tags = [part for name, value in TAGS.items() for part in ('-metadata', f'{name}={value}')]
    make_media('-i', os.path.join(FIX, fixture), '-map', '0', '-c', 'copy',
               *tags, '-metadata:s:a:0', 'comment=filmed at home', *output, '-y', str(path))
    return str(path)


@pytest.mark.parametrize('fixture', ['video_h264.mp4', 'video_vp9.webm', 'audio.mp3', 'audio_cover.mp3', 'audio.m4a',
                                     'audio_opus.ogg'])
def test_strip_metadata_leaves_the_sound_and_picture_alone(tmp_path, fixture):
    source, clean = tagged(tmp_path, fixture), str(tmp_path / ('clean' + os.path.splitext(fixture)[1]))
    video = fixture.startswith('video')
    strip_metadata(source, clean, video)
    before, after = run_ffprobe(source), run_ffprobe(clean)
    for value in (POSITION, 'filmed at home', 'IMG_0001', '2026-01-02'):
        assert value in str(before) and value not in str(after)
    kept = [s['codec_name'] for s in before['streams'] if s['codec_type'] == 'audio' or video]
    assert sorted(s['codec_name'] for s in after['streams']) == sorted(kept)
    assert float(after['format']['duration']) == pytest.approx(float(before['format']['duration']), abs=0.1)


def test_strip_metadata_puts_an_mp4s_index_first(tmp_path):
    clean = tmp_path / 'clean.mp4'
    strip_metadata(tagged(tmp_path, 'video_h264.mp4'), str(clean), True)
    content = clean.read_bytes()
    assert content.index(b'moov') < content.index(b'mdat')


def test_strip_metadata_keeps_a_phone_videos_rotation(tmp_path):
    turned, clean = tmp_path / 'turned.mov', tmp_path / 'clean.mov'
    make_media('-display_rotation', '90', '-i',
               os.path.join(FIX, 'video_h264.mp4'), '-c', 'copy', '-y', str(turned))
    strip_metadata(str(turned), str(clean), True)
    rotations = [[side.get('rotation') for s in run_ffprobe(str(path))['streams'] for side in s.get('side_data_list', [])]
                 for path in (turned, clean)]
    assert rotations[0] == rotations[1] == [90]


def test_strip_metadata_keeps_chapters(tmp_path):
    chapters = tmp_path / 'chapters.txt'
    chapters.write_text(';FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=500\ntitle=Opening\n')
    source, clean = tmp_path / 'source.mp3', tmp_path / 'clean.mp3'
    make_media('-i', os.path.join(FIX, 'audio.mp3'), '-i', str(chapters),
               '-map', '0:a', '-map_chapters', '1', '-c', 'copy', '-y', str(source))
    strip_metadata(str(source), str(clean), False)
    assert b'Opening' in clean.read_bytes()


def test_strip_metadata_of_a_broken_file_raises_without_its_path(tmp_path):
    with pytest.raises(MediaToolError) as error:
        strip_metadata(os.path.join(FIX, 'not_media.mp4'), str(tmp_path / 'clean.mp4'), True)
    assert FIX not in str(error.value) and str(tmp_path) not in str(error.value)
