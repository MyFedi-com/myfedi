"""Making a copy of another server's video: a Celery task, queued once per post by a reader's play
(app/video_copy_routes.py).

At most VIDEO_COPY_AT_ONCE copies are made at once across every worker (Redis slots, as the onion proxy's), one per post
and one fetch per remote host at a time (the host of what is fetched: a fediverse video's object, then the file it
names); a task that finds no slot queues itself again REQUEUE_SECONDS later, at most MAX_REQUEUES times, and is then
dropped (the next play queues it afresh).

Every fetch of a file is the onion proxy's guarded one (`fetch_guarded`: each hop checked against the SSRF guard and the
bans, no cookie, no Referer, the pinned client, the throughput floor and the disk reserve), held to VIDEO_COPY_MAX_BYTES
and BACKGROUND_SECONDS. A fediverse video's object is fetched again from its id (`fetch_object_capped`) and names its
files; one is chosen by its height (`chosen_file`).

The file is probed and kept as it is when it plays everywhere (one video stream, H.264 in yuv420p at a profile every
player decodes, AAC or no sound, MP4, short side at most VIDEO_COPY_MAX_SIDE), else transcoded to that with the upload
renditions' limits and stopped past VIDEO_COPY_MAX_BYTES.

A copy that fails is not kept, and the post is remembered as failed for the onion proxy's hour unless it was our own
disk that failed; one that would not fit in VIDEO_COPY_CAP_BYTES is not started, which says nothing of the post and is
not remembered.
"""
import math
import os
import pathlib
import uuid
from contextlib import suppress
from time import monotonic
from urllib.parse import urlsplit

import httpx
from flask import current_app
from redis.exceptions import RedisError

import app.extensions as app_pkg
from app.activitypub.fetch import fetch_object_capped
from app.extensions import celery, db
from app.models import Post
from app.onion_media import EXTENSIONS
from app.onion_media_fill import (BACKGROUND_SECONDS, MAX_REQUEUES, QUEUED_SECONDS, REQUEUE_SECONDS, SLOT_SLACK,
                                  Refused, answer_type, check_disk_reserve, fetch_guarded, give_back, is_banned,
                                  stream_body, take_slot)
from app.pinned_http import fetch_deadline
from app.shared.ffmpeg import MediaToolError, run_ffprobe, transcode, transcode_timeout
from app.utils import get_task_session, patch_db_session
from app.video_copy import (MAKING_SECONDS, copies_total, copy_dir, copy_path, evict, is_copyable, is_dead,
                            is_federated_video, remember_dead, source_of, source_path)

SLOT_KEY = 'video_copy:slot:{}'
MAKING_KEY = 'video_copy:making:{}'
HOST_KEY = 'video_copy:host:{}'
QUEUED_KEY = 'video_copy:queued:{}'     # one queued task per post in QUEUED_SECONDS
HOLD_SECONDS = MAKING_SECONDS + SLOT_SLACK   # a slot outlives its copy, and frees itself if a worker dies
# The H.264 profiles every player decodes (8-bit 4:2:0), as ffprobe names them; the transcode makes Main
PLAYABLE_PROFILES = frozenset({'Constrained Baseline', 'Baseline', 'Main', 'High'})
_absent_logged = False


class HostBusy(Exception):
    """Another fetch from the same remote host is under way: the copy is queued again, and nothing is remembered."""


class HostSlot:
    """The one fetch from a remote host at a time: `take` the slot of the host a url is on before fetching it (giving
    back any other one held), `release` once the fetching is over."""

    def __init__(self, client):
        self.client = client
        self.held = None

    def take(self, url: str) -> None:
        """Hold the slot of `url`'s host, or raise HostBusy. No slot is held after a refusal."""
        key = host_key(url)
        if self.held is not None and self.held[0] == key:
            return
        self.release()
        token = take_slot(key, HOLD_SECONDS, self.client)
        if token is None:
            raise HostBusy(key)
        self.held = (key, token)

    def release(self) -> None:
        """Give back the slot held, if any."""
        if self.held is not None:
            give_back(*self.held, self.client)
            self.held = None


def _bare_type(value) -> str | None:
    """A media type without its parameters, lower-cased; None for anything but a string."""
    return value.split(';')[0].strip().lower() if isinstance(value, str) else None


def _links(obj: dict) -> tuple[list[dict], list[dict]]:
    """The Links of a Video object's `url`, and apart from them those an HLS playlist Link's `tag` names (PeerTube's
    layout: a playlist's files may hold the video alone, its sound in a file of its own)."""
    value = obj.get('url')
    direct, playlist = [], []
    for entry in value if isinstance(value, list) else [value]:
        if isinstance(entry, dict):
            direct.append(entry)
            if isinstance(entry.get('tag'), list):
                playlist.extend(tag for tag in entry['tag'] if isinstance(tag, dict))
    return direct, playlist


def _whole(value) -> bool:
    """Whether a peer's value is a positive whole number (a bool is not)."""
    return type(value) is int and value > 0


def _pick(links: list[dict], max_side: int) -> str | None:
    """Of `links`' `video/mp4` Links with a height, the largest whose short side (the smaller of width and height when
    both are said, else the height) is at most `max_side`; when none is, the smallest larger one."""
    candidates = []
    for link in links:
        href = link.get('href')
        if _bare_type(link.get('mediaType')) != 'video/mp4' or not _whole(link.get('height')) or \
                not isinstance(href, str) or not href.lower().startswith(('http://', 'https://')):
            continue
        short = min(link['width'], link['height']) if _whole(link.get('width')) else link['height']
        candidates.append((short, href))
    under = [candidate for candidate in candidates if candidate[0] <= max_side]
    if under:
        return max(under, key=lambda candidate: candidate[0])[1]
    if candidates:
        return min(candidates, key=lambda candidate: candidate[0])[1]
    return None


def chosen_file(obj: dict, max_side: int) -> tuple[str, bool] | None:
    """The file to copy of a Video object, and whether it is one of an HLS playlist's (which must then prove to have
    sound). Its own `url` Links first (PeerTube's web videos, which carry their sound); an HLS playlist's `tag` Links
    only when it has none. None when it names no `video/mp4` file.
    """
    direct, playlist = _links(obj)
    if (href := _pick(direct, max_side)) is not None:
        return href, False
    if (href := _pick(playlist, max_side)) is not None:
        return href, True
    return None


def _file_url(url: str, federated: bool, host: HostSlot) -> tuple[str, bool]:
    """The file to fetch: the post's own url, or the one its fediverse object names (fetched again from its id, holding
    the object's host's slot); and whether it is an HLS playlist's file."""
    if not federated:
        return url, False
    if is_banned(url):
        raise Refused('the object is on a banned server')
    host.take(url)
    obj, reason = fetch_object_capped(url)
    if obj is None:
        raise Refused(reason)
    chosen = chosen_file(obj, current_app.config['VIDEO_COPY_MAX_SIDE'])
    if chosen is None:
        raise Refused('the object names no video/mp4 file')
    return chosen


def _store(response: httpx.Response, temporary: pathlib.Path, deadline: float) -> str:
    """Stream a video answer to `temporary` under VIDEO_COPY_MAX_BYTES, the deadline, the throughput floor and the
    disk reserve."""
    content_type = answer_type(response, lambda bare: bare.startswith('video/') and bare in EXTENSIONS)
    stream_body(response, temporary, deadline, current_app.config['VIDEO_COPY_MAX_BYTES'],
                lambda _written: check_disk_reserve(temporary.parent))
    return content_type


def _is_picture(stream: dict) -> bool:
    """Whether a video stream is an attached picture (cover art), not the video."""
    return isinstance(stream.get('disposition'), dict) and bool(stream['disposition'].get('attached_pic'))


def _video_streams(probe) -> list[dict]:
    """Every video stream ffprobe found, cover art included."""
    return [stream for stream in probe['streams'] if isinstance(stream, dict) and stream.get('codec_type') == 'video']


def _streams(probe) -> tuple[dict, list[dict], dict]:
    """The first video stream (not cover art), the audio streams and the format of ffprobe's `probe`, or
    MediaToolError when it names no video with dimensions."""
    if not isinstance(probe, dict) or not isinstance(probe.get('streams'), list):
        raise MediaToolError('ffprobe output was unreadable')
    streams = [stream for stream in probe['streams'] if isinstance(stream, dict)]
    video = next((stream for stream in _video_streams(probe) if not _is_picture(stream)), None)
    if video is None:
        raise MediaToolError('the file has no video stream')
    if not (_whole(video.get('width')) and _whole(video.get('height'))):
        raise MediaToolError('the video has no dimensions')
    audio = [stream for stream in streams if stream.get('codec_type') == 'audio']
    fmt = probe.get('format') if isinstance(probe.get('format'), dict) else {}
    return video, audio, fmt


def _is_mp4(fmt: dict) -> bool:
    """MP4, not QuickTime: ffprobe names both `mov,mp4,...`, and a QuickTime file's brand is `qt`."""
    names = fmt.get('format_name')
    tags = fmt.get('tags') if isinstance(fmt.get('tags'), dict) else {}
    brand = tags.get('major_brand')
    return isinstance(names, str) and 'mp4' in names.split(',') and \
        not (isinstance(brand, str) and brand.strip().lower() == 'qt')


def _plays_everywhere(video: dict) -> bool:
    """H.264 in yuv420p at a profile every player decodes."""
    return video.get('codec_name') == 'h264' and video.get('pix_fmt') == 'yuv420p' and \
        video.get('profile') in PLAYABLE_PROFILES


def plays_as_is(probe, max_side: int) -> bool:
    """Whether a probed file is kept as it is: one video stream, not a picture, that plays everywhere
    (`_plays_everywhere`), AAC sound or none, in MP4, short side at most `max_side`."""
    video, audio, fmt = _streams(probe)
    return len(_video_streams(probe)) == 1 and _plays_everywhere(video) and \
        all(stream.get('codec_name') == 'aac' for stream in audio) and _is_mp4(fmt) and \
        min(video['width'], video['height']) <= max_side


def _seconds(probe: dict) -> int:
    """The probed duration in whole seconds, rounded up, for the transcode's time limit; 0 when it is not known."""
    try:
        duration = float(probe['format']['duration'])
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0
    return math.ceil(duration) if math.isfinite(duration) and duration > 0 else 0


def _playable(fetched: pathlib.Path, temporaries: list, from_playlist: bool = False) -> pathlib.Path:
    """`fetched`, when it plays as it is, else its transcode (a temporary file of its own): H.264 and AAC in MP4, the
    short side the source's or VIDEO_COPY_MAX_SIDE, whichever is smaller (never enlarged), its index at the front. An
    HLS playlist's file without sound is refused (`from_playlist`): its sound is in another file, and a silent copy is
    never kept."""
    max_side = current_app.config['VIDEO_COPY_MAX_SIDE']
    probe = run_ffprobe(str(fetched))
    if from_playlist and not _streams(probe)[1]:
        raise MediaToolError('the playlist file has no sound')
    if plays_as_is(probe, max_side):
        return fetched
    video, _audio, _fmt = _streams(probe)
    side = min(video['width'], video['height'], max_side)
    side -= side % 2   # H.264 needs even sides, and scale's -2 keeps the other even
    if side < 2:
        raise MediaToolError('the video is too small to transcode')
    out = _temporary(fetched.parent, temporaries)
    index = video.get('index')
    transcode(str(fetched), str(out), side, video['height'] > video['width'], transcode_timeout(_seconds(probe)),
              max_bytes=current_app.config['VIDEO_COPY_MAX_BYTES'],
              video_stream=index if type(index) is int and index >= 0 else None)
    made, _audio, _fmt = _streams(run_ffprobe(str(out)))
    if not _plays_everywhere(made):
        raise MediaToolError('the transcode does not play everywhere')
    return out


def _temporary(directory: pathlib.Path, temporaries: list) -> pathlib.Path:
    """A path for a new temporary file, noted in `temporaries` for the caller to delete. Its name is one
    app.video_copy's eviction cleans up after a worker that died.
    """
    path = directory / f'.tmp-{uuid.uuid4().hex}'
    temporaries.append(path)
    return path


def _still_wanted(post_id: int, url: str) -> bool:
    """Whether the post may still have a copy, and its url is the one the copy was made from: it may have been deleted
    or edited meanwhile.
    """
    post = db.session.get(Post, post_id, populate_existing=True)
    wanted = is_copyable(post) and post.url == url
    db.session.commit()
    return wanted


def make_copy(post_id: int, url: str, federated: bool, directory: pathlib.Path,
              host: HostSlot | None = None) -> pathlib.Path | None:
    """The copy of post `post_id` (from `url`, a fediverse object's id when `federated`) in `directory`, or None. Raises
    only HostBusy, when another fetch from a host it must fetch from is under way.

    A refusal or a failure is remembered for an hour (`remember_dead`); a failure of the directory or its disk (NoRoom
    included) is not, since it says nothing about the post. Each fetch holds its host's slot in `host`, given back once
    the fetching is over. Beside the copy is the url it was made from (`source_path`), in place before the copy is. No
    temporary file is left behind.
    """
    host = host if host is not None else HostSlot(app_pkg.redis_client)
    temporaries = []
    started = monotonic()
    try:
        try:
            check_disk_reserve(directory)
            file_url, from_playlist = _file_url(url, federated, host)
            fetched = _temporary(directory, temporaries)
            left = started + BACKGROUND_SECONDS - monotonic()
            if left <= 0:
                raise Refused('no time was left to fetch the file')
            host.take(file_url)
            with fetch_deadline(left):
                fetch_guarded(file_url, lambda response: _store(response, fetched, started + BACKGROUND_SECONDS))
        finally:
            host.release()
        final = _playable(fetched, temporaries, from_playlist)
        size = final.stat().st_size
        if size > current_app.config['VIDEO_COPY_MAX_BYTES']:
            raise Refused(f'the copy is {size} bytes, over the cap')
        if not _still_wanted(post_id, url):
            current_app.logger.info(f'video copy: post {post_id} changed while its copy was made, not kept')
            return None
        source = _temporary(directory, temporaries)
        source.write_text(url, encoding='utf-8')
        os.replace(source, source_path(directory, post_id))
        path = copy_path(directory, post_id)
        os.replace(final, path)
        return path
    except HostBusy:
        raise
    except OSError as error:   # the copy directory or its disk (NoRoom), not the remote server
        current_app.logger.warning(f'video copy: could not store the copy of post {post_id}: {type(error).__name__}')
        return None
    except Exception as error:   # Refused, httpx errors, ffprobe or ffmpeg: anything the remote's file caused
        current_app.logger.info(f'video copy: no copy of post {post_id}: {type(error).__name__}')
        remember_dead(post_id)
        return None
    finally:
        for temporary in temporaries:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def usable_dir() -> pathlib.Path | None:
    """VIDEO_COPY_DIR when it is set and is a writable directory, else None (warned once a process when it is set)."""
    global _absent_logged
    directory = copy_dir()
    if directory is None:
        return None
    if directory.is_dir() and os.access(directory, os.W_OK | os.X_OK):
        return directory
    if not _absent_logged:   # never created here: absent means its volume is not mounted, or is locked
        _absent_logged = True
        current_app.logger.warning('video copy directory unavailable, no copy made')
    return None


def _has_room(directory: pathlib.Path) -> bool:
    """Whether a copy of the largest size fits under VIDEO_COPY_CAP_BYTES, after an eviction when it does not."""
    config = current_app.config
    needed, cap = config['VIDEO_COPY_MAX_BYTES'], config['VIDEO_COPY_CAP_BYTES']
    total = copies_total(directory)
    if total is not None and total + needed > cap and needed <= cap:   # one that never fits evicts nothing
        evict(reserve=needed)
        total = copies_total(directory)
    return total is not None and total + needed <= cap


def _take_copy_slot() -> tuple[str, str] | None:
    """One of the VIDEO_COPY_AT_ONCE slots, as its key and token for `give_back`, or None when none is free."""
    for slot in range(current_app.config['VIDEO_COPY_AT_ONCE']):
        key = SLOT_KEY.format(slot)
        token = take_slot(key, HOLD_SECONDS, app_pkg.redis_client)
        if token is not None:
            return key, token
    return None


def host_key(url: str) -> str:
    """The slot key of `url`'s host."""
    return HOST_KEY.format(urlsplit(url).hostname or '')


def _requeue(post_id: int, attempt: int) -> None:
    """Queue the task again for later, or drop it after MAX_REQUEUES or when Redis cannot answer."""
    if attempt >= MAX_REQUEUES:
        current_app.logger.info(f'video copy: post {post_id} was not copied, no slot came free')
        return
    try:
        app_pkg.redis_client.set(_queued_key(post_id), '1', ex=QUEUED_SECONDS)   # still queued: no duplicate
    except RedisError:
        current_app.logger.warning('video copy: the store is unavailable, the copy is dropped')
        return
    copy_task.apply_async((post_id, attempt + 1), countdown=REQUEUE_SECONDS)


def _copy(post_id: int, attempt: int) -> None:
    """`copy_task`'s work: every check that the copy is still wanted and not already made, the slots, then `make_copy`.
    The slots are given back whatever happens.
    """
    directory = usable_dir()
    if directory is None:
        return
    post = db.session.get(Post, post_id)
    if not is_copyable(post):
        return
    url, federated = post.url, is_federated_video(post)
    db.session.commit()   # no transaction held open through the fetch and the transcode
    if _made_or_dead(directory, post_id, url):
        return
    client = app_pkg.redis_client
    held = []
    host = HostSlot(client)
    try:
        making = take_slot(MAKING_KEY.format(post_id), HOLD_SECONDS, client)
        if making is None:   # another task is making it, or the store cannot answer
            return
        held.append((MAKING_KEY.format(post_id), making))
        if _made_or_dead(directory, post_id, url):   # a task that held the post's slot until now made it, or failed
            return
        slot = _take_copy_slot()
        if slot is None:
            _requeue(post_id, attempt)
            return
        held.append(slot)
        if not _has_room(directory):
            current_app.logger.info(f'video copy: no room for a copy of post {post_id}, not started')
            return
        try:
            make_copy(post_id, url, federated, directory, host)
        except HostBusy:
            _requeue(post_id, attempt)
    finally:
        host.release()
        for key, token in held:
            give_back(key, token, client)


def _made_or_dead(directory: pathlib.Path, post_id: int, url: str) -> bool:
    """Whether the post has a copy made from `url` (its url as it is), or its copy failed within the hour."""
    return (copy_path(directory, post_id).exists() and source_of(directory, post_id) == url) or is_dead(post_id)


@celery.task
def copy_task(post_id: int, attempt: int = 0) -> None:
    """Make post `post_id`'s copy, or queue this task again when no slot is free. `attempt` counts the re-queues; the
    one after MAX_REQUEUES is dropped."""
    session = get_task_session()
    try:
        with patch_db_session(session):
            _copy(post_id, attempt)
    finally:
        session.close()


def _queued_key(post_id: int) -> str:
    """The key that keeps a post from being queued twice."""
    return QUEUED_KEY.format(int(post_id))


def queue_copy(post_id: int) -> bool:
    """Queue `copy_task` for the post unless it was queued within QUEUED_SECONDS. False when the store cannot answer:
    nothing is queued, since the de-duplication key cannot be kept."""
    try:
        if app_pkg.redis_client.set(_queued_key(post_id), '1', nx=True, ex=QUEUED_SECONDS):
            copy_task.delay(post_id)
    except RedisError:
        current_app.logger.warning('video copy: the store is unavailable, nothing queued')
        return False
    return True
