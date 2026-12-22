"""Copies of other servers' videos, played from this server through the C2S API (spec
2026-12-22-c2s-video-copies-design §5): which posts get one (V1), the signed address a reader plays it at (V2, V3),
where it is kept, what is remembered of a failed one (V5), and keeping and deleting copies (V6).

This is the onion media proxy's design (app/onion_media.py, app/onion_media_fill.py) with another trigger and another
store: the copies live in VIDEO_COPY_DIR, one file a post named by its id only (`<post id>.mp4`), written as a
`.tmp-*` file and renamed into place only when complete, beside it the url it was made from (`<post id>.src`): a copy
is served only while that is still the post's url. Their state (failed, queued, the slots) is in the app's own
Redis, not the RAM-only onion store. VIDEO_COPY_DIR unset turns the feature off; the directory is never created here
(absent means its volume is not mounted or is locked). The copy is made by app/video_copy_fill.py and served by
app/video_copy_routes.py.
"""
import hashlib
import hmac
import math
import os
import pathlib
import re
import time

from flask import current_app, has_app_context
from redis.exceptions import RedisError
from sqlalchemy import event, inspect as sa_inspect
from sqlalchemy.orm import Session

import app.extensions as app_pkg
from app.extensions import celery, db
from app.constants import POST_TYPE_VIDEO
from app.models import Post, is_hosted_url
from app.onion_media import EVICT_TARGET, TEMPORARY_FILE
from app.onion_media_fill import BACKGROUND_SECONDS, DEAD_SECONDS, SLOT_SLACK
from app.shared.ffmpeg import PROBE_TIMEOUT_S, TRANSCODE_MAX_S
from app.celery_acting import ACTING_HEADER
from app.utils import get_task_session, is_video_hosting_site, is_video_url

COPY_FILE = re.compile(r'([1-9][0-9]{0,9})\.mp4')
SOURCE_FILE = re.compile(r'([1-9][0-9]{0,9})\.src')
# The address's last part: the reader's id, the unix time it expires at, and the HMAC of the post's id, the reader's
# and that time, dot-separated
SIGNATURE = re.compile(r'([1-9][0-9]{0,9})\.([1-9][0-9]{0,11})\.([0-9a-f]{64})')
# An address's expiry is rounded up to a whole hour, so that the reads of one hour give a reader the same address (and
# the app's player and its cache see one video, not a new one each read): a technical choice, not a policy value
EXPIRY_STEP = 3600
DEAD_KEY = 'video_copy:dead:{}'
# The longest one copy is made for: its fetches, two probes (the file, then the transcode's output) and the transcode
MAKING_SECONDS = BACKGROUND_SECONDS + 2 * PROBE_TIMEOUT_S + TRANSCODE_MAX_S
# A temporary file older than this belongs to no copy still being made (the onion cache's hour is shorter than a copy)
TEMPORARY_MAX_AGE = MAKING_SECONDS + SLOT_SLACK
DAY_SECONDS = 24 * 3600
_PG_INT_MAX = 2 ** 31 - 1
_CHANGED = 'video_copy_changed_posts'
# A post's copy goes when any of these change: a deletion, or its video (V6). Not an edit time: PeerTube's Updates of
# its likes set that, and the video is the same
_WATCHED = ('url', 'deleted', 'type')


# ---------------------------------------------------------------------------------------------------------------- V1

def is_federated_video(post) -> bool:
    """Whether `post` was filed from another server's fediverse `Video` object: its url is that object's id."""
    return bool(post.ap_id) and post.url == post.ap_id and not post.is_local()


def is_copyable(post) -> bool:
    """V1: a post that is not deleted, of type video, whose video is held elsewhere: its url a video file on another
    server, or the id of the fediverse Video it was filed from. Not a video site's page, nor this server's upload."""
    if post is None or post.deleted or post.type != POST_TYPE_VIDEO:
        return False
    url = post.url
    if not isinstance(url, str) or not url.lower().startswith(('http://', 'https://')) or is_hosted_url(url):
        return False
    if is_federated_video(post):   # a PeerTube object id is a `videos/watch` page, and still a fediverse video
        return True
    return is_video_url(url) and not is_video_hosting_site(url)


# ----------------------------------------------------------------------------------------------------------- V2, V3

def _key() -> bytes:
    return hashlib.sha256(f"{current_app.config['SECRET_KEY']}:c2s-video".encode()).digest()


def _sign(post_id: int, reader_id: int, expires: int) -> str:
    return hmac.new(_key(), f'{post_id}:{reader_id}:{expires}'.encode(), hashlib.sha256).hexdigest()


def address(post_id: int, reader_id: int, base: str) -> str:
    """The copy's address for this reader, under `base` (the reader's own domain). It expires VIDEO_COPY_ADDRESS_SECONDS
    after it is given, rounded up to the next whole hour (EXPIRY_STEP)."""
    lifetime = current_app.config['VIDEO_COPY_ADDRESS_SECONDS']
    expires = math.ceil((time.time() + lifetime) / EXPIRY_STEP) * EXPIRY_STEP
    return f'{base}/c2s/video/{post_id}/{reader_id}.{expires}.{_sign(post_id, reader_id, expires)}'


def reader_of(post_id: int, signature: str) -> int | None:
    """The reader's id when `signature` is one this server gave them for `post_id` and it has not expired, else None.
    Constant time."""
    found = SIGNATURE.fullmatch(signature)
    if found is None or not 0 < post_id <= _PG_INT_MAX or int(found.group(1)) > _PG_INT_MAX:
        return None
    reader_id, expires = int(found.group(1)), int(found.group(2))
    if not hmac.compare_digest(found.group(3), _sign(post_id, reader_id, expires)) or expires <= time.time():
        return None
    return reader_id


def _positive_int(value) -> bool:
    return type(value) is int and value > 0


def scaled(width: int, height: int, max_side: int) -> tuple[int, int]:
    """`width` by `height` with its short side at most `max_side`, as the transcode scales it (never enlarged, the
    long side kept in proportion and even)."""
    short = min(width, height)
    if short <= max_side:
        return width, height
    side = max_side - max_side % 2
    long = max(2, round(max(width, height) * side / short / 2) * 2)
    return (long, side) if width >= height else (side, long)


def copy_document(post, reader, base: str, document: dict) -> dict | None:
    """V2: the copy's `Document` for a V1 post as `reader` reads it, or None (the feature off, or not V1): `duration`,
    and `width` and `height` scaled to the copy's size, when the post's object said them."""
    if copy_dir() is None or not is_copyable(post):
        return None
    entry = {'type': 'Document', 'mediaType': 'video/mp4', 'url': address(post.id, reader.id, base)}
    duration = document.get('duration')
    if isinstance(duration, str) and duration:
        entry['duration'] = duration
    width, height = document.get('width'), document.get('height')
    if _positive_int(width) and _positive_int(height):
        entry['width'], entry['height'] = scaled(width, height, current_app.config['VIDEO_COPY_MAX_SIDE'])
    return entry


# ----------------------------------------------------------------------------------------------------------- store

def copy_dir() -> pathlib.Path | None:
    """VIDEO_COPY_DIR, or None while it is unset (the feature is off)."""
    directory = current_app.config.get('VIDEO_COPY_DIR')
    return pathlib.Path(directory) if directory else None


def copy_path(directory: pathlib.Path, post_id: int) -> pathlib.Path:
    """The copy of post `post_id`: named from the id alone, never from anything a request or a peer said."""
    return directory / f'{int(post_id)}.mp4'


def source_path(directory: pathlib.Path, post_id: int) -> pathlib.Path:
    """The url post `post_id`'s copy was made from, beside the copy."""
    return directory / f'{int(post_id)}.src'


def source_of(directory: pathlib.Path, post_id: int) -> str | None:
    """The url the post's copy was made from, or None when it is not known (no copy, or it cannot be read)."""
    try:
        return source_path(directory, post_id).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return None


def is_current(directory: pathlib.Path, post) -> bool:
    """Whether the post's copy, if there is one, was made from its url as it is now."""
    return source_of(directory, post.id) == post.url


def drop(directory: pathlib.Path, post_id: int) -> None:
    """Delete the post's copy and its source. Raises OSError (a missing file is no error)."""
    copy_path(directory, post_id).unlink(missing_ok=True)
    source_path(directory, post_id).unlink(missing_ok=True)


def _dead_key(post_id: int) -> str:
    return DEAD_KEY.format(int(post_id))


def is_dead(post_id: int) -> bool:
    """V5: whether the post's copy was refused or failed within the last hour. False when Redis cannot answer."""
    try:
        return bool(app_pkg.redis_client.exists(_dead_key(post_id)))
    except RedisError:
        return False


def remember_dead(post_id: int) -> None:
    try:
        app_pkg.redis_client.set(_dead_key(post_id), '1', ex=DEAD_SECONDS)
    except RedisError as error:
        current_app.logger.warning(f'video copy: could not remember post {post_id} as failed: {type(error).__name__}')


def forget(post_id: int, post=None) -> None:
    """Delete the post's copy, unless `post` (the post as it is now) is still V1 and its copy was made from its url,
    and what is remembered of a failed one: the post was deleted, or its video changed (V6)."""
    directory = copy_dir()
    if directory is None:
        return
    try:
        if not (is_copyable(post) and is_current(directory, post)):
            drop(directory, post_id)
    except OSError as error:   # the volume is locked, or the directory is not one: nothing of ours to delete
        current_app.logger.warning(f'video copy: could not delete the copy of post {post_id}: {type(error).__name__}')
    try:
        app_pkg.redis_client.delete(_dead_key(post_id))
    except RedisError:
        pass   # it lapses within the hour by itself


@celery.task
def forget_task(post_id: int) -> None:
    """`forget` on the `video_copies` queue, whose worker has VIDEO_COPY_DIR mounted: queued when a commit deleted the
    post or changed its video. It reads the post afresh, in a session of its own."""
    session = get_task_session()
    try:
        forget(post_id, session.get(Post, post_id))
    finally:
        session.close()


# ---------------------------------------------------------------------------------------------------------------- V6

def _scan(directory) -> tuple[list[tuple[float, int, str, int]], int, int] | None:
    """The copies (mtime, size, path, post id), their total, and the bytes of stale temporary files deleted; None when
    the directory cannot be read. Only regular files named like a copy, its source or a temporary file are looked at,
    and a symlink is never followed, so anything else in the directory stays. A source with no copy beside it is
    deleted once it is as old as a stale temporary file (until then its copy may be being renamed into place)."""
    try:
        entries = list(os.scandir(directory))
    except OSError:     # absent (its volume is locked) or not a directory
        return None
    copies, total, freed, now = [], 0, 0, time.time()
    for entry in entries:
        if not entry.is_file(follow_symlinks=False):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
            if TEMPORARY_FILE.fullmatch(entry.name):
                if now - info.st_mtime > TEMPORARY_MAX_AGE:
                    os.unlink(entry.path)
                    freed += info.st_size
            elif found := COPY_FILE.fullmatch(entry.name):
                copies.append((info.st_mtime, info.st_size, entry.path, int(found.group(1))))
                total += info.st_size
            elif (found := SOURCE_FILE.fullmatch(entry.name)) and now - info.st_mtime > TEMPORARY_MAX_AGE and \
                    not os.path.lexists(os.path.join(directory, f'{found.group(1)}.mp4')):
                os.unlink(entry.path)
        except FileNotFoundError:   # a concurrent eviction or copy removed it
            continue
    return copies, total, freed


def _unlink(path: str) -> None:
    """Delete a copy and its source."""
    for name in (path, path[:-len('.mp4')] + '.src'):
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def copies_total(directory) -> int | None:
    """The bytes all copies take, or None when the directory cannot be read."""
    scanned = _scan(directory)
    return None if scanned is None else scanned[1]


def evict(reserve: int = 0) -> int:
    """V6, bytes freed. Deletes stale temporary files; the copies unplayed for VIDEO_COPY_KEEP_DAYS (a play refreshes
    the mtime); the copies of posts that are gone or no longer V1, or not made from the post's url as it is now (a
    deletion or an edit the commit hook missed, such as a bulk update); then, while the copies and `reserve` more (a copy about to be made) pass VIDEO_COPY_CAP_BYTES,
    the least recently played, until they are at 90% of it."""
    directory = copy_dir()
    if directory is None:
        return 0
    scanned = _scan(directory)
    if scanned is None:
        return 0
    copies, total, freed = scanned
    config = current_app.config
    oldest = time.time() - config['VIDEO_COPY_KEEP_DAYS'] * DAY_SECONDS
    wanted = _copyable_ids(directory, [post_id for _mtime, _size, _path, post_id in copies])
    kept = []
    for mtime, size, path, post_id in copies:
        if mtime < oldest or post_id not in wanted:
            _unlink(path)
            total, freed = total - size, freed + size
        else:
            kept.append((mtime, size, path))
    cap = config['VIDEO_COPY_CAP_BYTES']
    if total + reserve > cap:
        for _mtime, size, path in sorted(kept):
            if total + reserve <= cap * EVICT_TARGET:
                break
            _unlink(path)
            total, freed = total - size, freed + size
    return freed


def _copyable_ids(directory, post_ids: list[int]) -> set[int]:
    """Of `post_ids`, the posts still V1 whose copy was made from their url as it is now."""
    if not post_ids:
        return set()
    return {post.id for post in db.session.query(Post).filter(Post.id.in_(post_ids))
            if is_copyable(post) and is_current(pathlib.Path(directory), post)}


# ------------------------------------------------------------------------------- deleted posts, and changed videos

def _was_video(row, deleted: bool = False) -> bool:
    """Whether the post is, or may have been before this flush, of type video: only those can have a copy. A type
    changed from a value never loaded may have been; so may a deleted row's whose type was not loaded (it can no
    longer be read). Any other row's type is read, from the row as it is (its type unchanged)."""
    state = sa_inspect(row)
    history = state.attrs['type'].history
    if history.has_changes():
        return POST_TYPE_VIDEO in history.added or POST_TYPE_VIDEO in history.deleted or not history.deleted
    if deleted and 'type' not in state.dict:
        return True
    return row.type == POST_TYPE_VIDEO


@event.listens_for(Session, 'after_flush')
def _note_changed_posts(session, flush_context):
    """A flush that deletes a video post, or changes its url, type or deletion: its copy goes when it commits.
    The history is still the flush's own here (after_flush runs before it is reset)."""
    changed = {row.id for row in session.deleted
               if isinstance(row, Post) and row.id is not None and _was_video(row, deleted=True)}
    for row in session.dirty:
        if isinstance(row, Post) and row.id is not None:
            attrs = sa_inspect(row).attrs
            if any(attrs[name].history.has_changes() for name in _WATCHED) and _was_video(row):
                changed.add(row.id)
    if changed:
        session.info.setdefault(_CHANGED, set()).update(changed)


@event.listens_for(Session, 'after_commit')
def _forget_after_commit(session):
    """Queue `forget_task` for each changed post, where the copies are kept (the process that committed may not have
    VIDEO_COPY_DIR mounted). The outermost commit only: a savepoint's release is not the commit. The task acts as the
    primary domain (it fetches nothing), named here since the committed session can emit no SQL to look one up. The
    commit stands whatever happens to the queuing: the daily eviction and the route's source check catch a copy whose
    task was lost."""
    if session.in_nested_transaction():
        return
    changed = session.info.pop(_CHANGED, None)
    if changed and has_app_context() and copy_dir() is not None:
        for post_id in sorted(changed):
            try:
                forget_task.apply_async((post_id,), headers={ACTING_HEADER: None})
            except Exception as error:   # the broker is down: kombu's errors, Redis's, the socket's
                current_app.logger.warning(f'video copy: could not queue the deletion of post {post_id}\'s copy: '
                                           f'{type(error).__name__}')


@event.listens_for(Session, 'after_soft_rollback')
def _keep_on_rollback(session, previous_transaction):
    """A rolled-back change deletes nothing. Only the outermost rollback: a savepoint's leaves the outer one's."""
    if previous_transaction.parent is None:
        session.info.pop(_CHANGED, None)
