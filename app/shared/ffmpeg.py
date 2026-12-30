"""ffprobe and ffmpeg in a sandbox: local files only, 1 GiB of address space, and 60 s for a probe or a picture. A
transcode's limit grows with the video's length instead, up to an hour, and an HLS packaging's is its caller's."""
import json
import os
import re
import resource
import subprocess
import time
from contextlib import suppress

from app.shared.picture_metadata import clean_picture

PROBE_TIMEOUT_S = 60
ADDRESS_SPACE_BYTES = 1024 * 1024 * 1024   # less is too tight for ffmpeg 7 on a phone-size video
# Protocols are not enough: ffmpeg probes content to pick a demuxer, so a playlist demuxer (hls, concat,
# ...) could follow `file:` references to other local files. Only the demuxers of accepted media may run.
_INPUT_LIMITS = ['-protocol_whitelist', 'file',
                 '-format_whitelist', 'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,ogg']
# One thread for the decoder (before -i) and one for the JPEG encoder (after it): ffmpeg's default is one per core for
# each, whose buffers can outgrow ADDRESS_SPACE_BYTES on a many-core host. One frame needs no more.
_DECODE_LIMITS = ['-threads', '1']
_ENCODE_LIMITS = ['-threads', '1']
# Two encoder threads at 480p or less stay well inside ADDRESS_SPACE_BYTES. One rendition may take TRANSCODE_BASE_S plus
# TRANSCODE_PER_SECOND per second of video, and all of one upload's together TRANSCODE_MAX_S: the duration is the
# uploader's container's claim, so it can only ever earn the cap. At most 60 frames a second are encoded, whatever rate
# the file claims.
TRANSCODE_BASE_S, TRANSCODE_PER_SECOND, TRANSCODE_MAX_S = 120, 4, 60 * 60
_TRANSCODE_ENCODE = ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '26', '-profile:v', 'main', '-pix_fmt', 'yuv420p',
                     '-c:a', 'aac', '-b:a', '128k', '-ac', '2', '-movflags', '+faststart', '-fpsmax', '60', '-threads', '2',
                     '-f', 'mp4']


# An H.264 stream whose colour labels (its VUI: primaries, transfer, matrix) hold values the standard reserves:
# ffmpeg 7.1 will not build the decoder's filter graph for it ('Invalid color space'), where ffmpeg 9 reads them as
# unspecified. The retry rewrites the three labels to 2, unspecified, in the stream before it is decoded; only after
# that failure, so a correct label is never thrown away.
_RESERVED_COLOUR = 'Invalid color space'
_UNSPECIFIED_COLOUR = ['-bsf:v', 'h264_metadata=colour_primaries=2:transfer_characteristics=2:matrix_coefficients=2']


class MediaToolError(Exception):
    """ffprobe or ffmpeg failed, timed out or is not installed. Its message names no file path."""


class ReservedColourError(MediaToolError):
    """ffmpeg refused the stream's colour labels (_RESERVED_COLOUR)."""


def _limit_address_space():
    """Run in the child before the tool starts, so a hostile file cannot take the host's memory."""
    resource.setrlimit(resource.RLIMIT_AS, (ADDRESS_SPACE_BYTES, ADDRESS_SPACE_BYTES))


def _run(cmd: list, private_paths: tuple = (), timeout_s: float = PROBE_TIMEOUT_S) -> bytes:
    """Run one tool in the sandbox and return its output. Failures raise MediaToolError, with `private_paths` taken out
    of the message, which may be shown to the uploader."""
    try:
        # PATH and no secret: the tools parse untrusted bytes, and the app's environment holds its secrets. One malloc
        # arena: glibc's default of one per thread reserves 64 MiB of ADDRESS_SPACE_BYTES for each of ffmpeg's threads
        done = subprocess.run(cmd, capture_output=True, timeout=timeout_s, preexec_fn=_limit_address_space,
                              stdin=subprocess.DEVNULL, check=False,
                              env={'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'MALLOC_ARENA_MAX': '1'})
    except subprocess.TimeoutExpired:
        raise MediaToolError(f'{cmd[0]} timed out after {timeout_s} s')
    except FileNotFoundError:
        raise MediaToolError(f'{cmd[0]} is not installed')
    if done.returncode != 0:
        reason = done.stderr.decode(errors='replace')
        for private in private_paths:
            reason = reason.replace(private, '<file>')
        error = ReservedColourError if _RESERVED_COLOUR in reason else MediaToolError
        raise error(f'{cmd[0]} failed: {reason[:200]}')
    return done.stdout


def run_ffprobe(path: str) -> dict:
    """What ffprobe says of a local file: its `format` and `streams`."""
    out = _run(['ffprobe', '-v', 'error', '-print_format', 'json', '-show_format', '-show_streams',
                *_INPUT_LIMITS, 'file:' + path], (path,))
    try:
        return json.loads(out)
    except ValueError:
        raise MediaToolError('ffprobe output was unreadable')


def _require_image(out_path: str) -> None:
    """Raise MediaToolError unless ffmpeg wrote a picture."""
    # ffmpeg exits 0 and writes nothing when -ss is past the end.
    if not (os.path.getsize(out_path) if os.path.exists(out_path) else 0):
        raise MediaToolError('ffmpeg wrote no image')


def _decode(before_input: list, path: str, after_input: list, private_paths: tuple,
            timeout_s: float = PROBE_TIMEOUT_S) -> None:
    """ffmpeg decoding `path` in the sandbox; once more with its colour labels unspecified if ffmpeg refused them,
    within the same `timeout_s`: a stream that changes its labels late cannot earn a second time limit."""
    def command(extra):
        return ['ffmpeg', '-nostdin', '-v', 'error', *_INPUT_LIMITS, *_DECODE_LIMITS, *extra, *before_input,
                '-i', 'file:' + path, *after_input]
    started = time.monotonic()
    try:
        _run(command([]), private_paths, timeout_s)
    except ReservedColourError as refused:
        left = timeout_s - (time.monotonic() - started)
        if left <= 0:
            raise
        try:
            _run(command(_UNSPECIFIED_COLOUR), private_paths, left)
        except MediaToolError:   # not H.264 (h264_metadata applies to nothing else): the first reason stands
            raise refused


def extract_frame(path: str, at_s: float, out_path: str) -> None:
    """Write the video frame at `at_s` seconds to `out_path`; MediaToolError when the video ends before it."""
    _decode(['-ss', f'{at_s:.3f}'], path, [*_ENCODE_LIMITS, '-frames:v', '1', '-y', 'file:' + out_path],
            (path, out_path))
    _require_image(out_path)


def extract_cover(path: str, out_path: str) -> None:
    """Write the picture embedded in an audio file (its first video stream) to `out_path`."""
    _decode([], path, [*_ENCODE_LIMITS, '-an', '-map', '0:v:0', '-frames:v', '1', '-y', 'file:' + out_path],
            (path, out_path))
    _require_image(out_path)


_IN_STREAM_METADATA = {'h264', 'av1'}   # VP9 has nowhere to keep any
_MAX_PICTURES = 2_000_000   # over 9 hours at 60 a second
_PACKET = re.compile(rb'^packet\|size=([^|\n]*)\|pos=([^|\n]*)', re.MULTILINE)
_WEBM_CODECS = {'vp8', 'vp9', 'av1', 'opus', 'vorbis'}


def strip_metadata(path: str, out_path: str, video_codec: str | None, audio_codecs: list, max_bytes: int) -> None:
    """Copy an upload to `out_path`, in the format its extension names, without what the recording device or editor wrote
    beside the sound and picture or inside the picture stream: position, date, device, tags and comments. Only sound,
    chapters with their titles and, given a `video_codec` (None for an audio file), the first picture stream are kept,
    never encoded again, with its closed captions and rotation. Cover art goes, as a photo carries metadata of its own,
    and so do data streams, where some cameras log their position. MediaToolError for a copy over `max_bytes`: a crafted
    file could otherwise grow far past the upload limit."""
    webm = out_path.endswith('.webm')
    if video_codec not in _IN_STREAM_METADATA:
        _copy_streams(path, out_path, video_codec, max_bytes, webm and not _WEBM_CODECS.issuperset(audio_codecs))
        return
    if not webm:
        _copy_streams(path, out_path, video_codec, max_bytes)
        _clean_picture(out_path, video_codec)
        return
    between = out_path + '.mp4'   # the picture is cleaned in an MP4, whose packets ffprobe can place
    try:
        _copy_streams(path, between, video_codec, max_bytes)
        _clean_picture(between, video_codec)
        _copy_streams(between, out_path, video_codec, max_bytes,
                      not _WEBM_CODECS.issuperset([video_codec, *audio_codecs]))
    finally:
        with suppress(FileNotFoundError):
            os.unlink(between)


def _copy_streams(path: str, out_path: str, video_codec: str | None, max_bytes: int, matroska: bool = False) -> None:
    """`strip_metadata`'s copy, without what is beside the streams. `matroska` for a WebM file whose codecs ffmpeg's WebM
    writer refuses, such as H.264, which browsers record and play in WebM. An MP4's index goes first, so that a browser
    can start before it has the whole file."""
    streams = ['-map', '0:V:0'] if video_codec else []
    container = ['-movflags', '+faststart'] if out_path.endswith(('.mp4', '.mov', '.m4a')) else []
    if matroska:
        container = ['-f', 'matroska']
    _run(['ffmpeg', '-nostdin', '-v', 'error', *_INPUT_LIMITS, '-i', 'file:' + path, *streams, '-map', '0:a?',
          '-map_metadata:g', '-1', '-map_metadata:s', '-1', '-c', 'copy', *container,
          '-fs', str(max_bytes + 1), '-y', 'file:' + out_path], (path, out_path))
    if os.path.getsize(out_path) > max_bytes:
        raise MediaToolError('the file is too large without its metadata')


def _clean_picture(path: str, video_codec: str) -> None:
    """Clean an MP4's picture stream in place (app.shared.picture_metadata). The list of its packets is held as ffprobe's
    text and read one at a time: a crafted file can hold tens of millions."""
    out = _run(['ffprobe', '-v', 'error', '-select_streams', 'V:0', '-show_entries', 'stream=nal_length_size:packet=pos,size',
                '-read_intervals', f'%+#{_MAX_PICTURES + 1}', '-print_format', 'compact', *_INPUT_LIMITS, 'file:' + path],
               (path,))
    if not _PACKET.search(out):
        raise MediaToolError('the picture stream was unreadable')
    if out.count(b'packet|') > _MAX_PICTURES:
        raise MediaToolError('the video has too many pictures')
    length_size = re.search(rb'^stream\|nal_length_size=(\d+)', out, re.MULTILINE)
    packets = ((int(packet[2]), int(packet[1])) for packet in _PACKET.finditer(out))
    try:
        clean_picture(path, video_codec, packets, int(length_size[1]) if length_size else 0, PROBE_TIMEOUT_S)
    except ValueError as error:
        raise MediaToolError('the picture stream was unreadable') from error


def transcode_timeout(duration_s: int) -> int:
    """The seconds one rendition of a video of this length may take."""
    return min(TRANSCODE_MAX_S, TRANSCODE_BASE_S + duration_s * TRANSCODE_PER_SECOND)


def transcode(path: str, out_path: str, side: int, portrait: bool, timeout_s: int, max_bytes: int | None = None,
              video_stream: int | None = None) -> None:
    """An H.264/AAC MP4 of `path` whose short side is `side` (its width when `portrait`): the first video stream (or
    the stream numbered `video_stream`) and, if there is one, the first audio stream. With `max_bytes`, ffmpeg stops
    writing once the output passes it (`-fs`, set one byte above, so an output that hit the limit is larger than
    `max_bytes` and its caller can tell). The uploads' renditions pass neither."""
    scale = f'scale={side}:-2' if portrait else f'scale=-2:{side}'
    video = '0:v:0' if video_stream is None else f'0:{int(video_stream)}'
    limit = [] if max_bytes is None else ['-fs', str(int(max_bytes) + 1)]
    _decode([], path, ['-map', video, '-map', '0:a:0?', '-vf', scale, *_TRANSCODE_ENCODE, *limit, '-y',
                       'file:' + out_path], (path, out_path), timeout_s)


# A copy needs no more time than reading and writing the file, so it has the transcode's limit. Each variant is one
# fragmented MP4 whose fragments the playlist names by byte range.
HLS_SEGMENT_S = 6


def hls_package(path: str, playlist_path: str, media_path: str, timeout_s: int) -> None:
    """Repackage a finished MP4, never encoding it again: `path`'s first video stream and, if there is one, its first
    audio stream, as an HLS VOD playlist at `playlist_path` playing the one fragmented MP4 at `media_path` (named in the
    playlist by its file name)."""
    _run(['ffmpeg', '-nostdin', '-v', 'error', *_INPUT_LIMITS, '-i', 'file:' + path,
          '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy', '-f', 'hls', '-hls_time', str(HLS_SEGMENT_S),
          '-hls_playlist_type', 'vod', '-hls_segment_type', 'fmp4', '-hls_flags', 'single_file',
          '-hls_segment_filename', media_path, '-y', playlist_path], (path, playlist_path, media_path), timeout_s)
    if not (os.path.isfile(playlist_path) and os.path.getsize(media_path) if os.path.isfile(media_path) else 0):
        raise MediaToolError('ffmpeg wrote no HLS variant')
