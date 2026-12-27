"""Uploaded video and audio: who may upload, how big, what type, the media record and a podcast's episode fields; and
which linked videos need a thumbnail made here."""
import os
import re
import shutil
import uuid
from urllib.parse import urlparse

from app.constants import (COMMUNITY_KIND_PODCAST, COMMUNITY_KIND_VIDEO_CHANNEL, MEDIA_KIND_AUDIO,
                           MEDIA_KIND_VIDEO, POST_STATUS_PROCESSING, POST_TYPE_VIDEO)
from app.media_paths import MEDIA_DIRECTORY, media_of, served_path
from app.models import federation_base, media_local_path
from app.shared.tasks import task_selector
from app.utils import can_upload_audio, can_upload_video, ensure_directory_exists, get_setting, gibberish, is_video_url

SNIFF_BYTES = 64
DEFAULT_LIMITS = {MEDIA_KIND_VIDEO: 524288000, MEDIA_KIND_AUDIO: 209715200}
_KIND_OF_COMMUNITY = {COMMUNITY_KIND_VIDEO_CHANNEL: MEDIA_KIND_VIDEO, COMMUNITY_KIND_PODCAST: MEDIA_KIND_AUDIO}
_SWITCH = {MEDIA_KIND_VIDEO: can_upload_video, MEDIA_KIND_AUDIO: can_upload_audio}
_AUDIO_BRANDS = (b'M4A ', b'M4B ')
MEDIA_EXT = {'video/mp4': '.mp4', 'video/quicktime': '.mov', 'video/webm': '.webm',
             'audio/mpeg': '.mp3', 'audio/mp4': '.m4a', 'audio/ogg': '.ogg'}
COPY_CHUNK = 1024 * 1024


class MediaRefused(Exception):
    """store_uploaded_media's refusal, raised by edit_post so the web form can show it as a field error."""


def media_kind_for(community) -> str | None:
    """The kind of file the community's posts carry (video, audio), or None for a community that takes no uploads."""
    return _KIND_OF_COMMUNITY.get(community.kind)


def can_upload_media(user, community) -> bool:
    """Whether `user` may upload to `community`: a moderator of a video channel or podcast, with the site's permission
    for that kind."""
    kind = media_kind_for(community)
    return kind is not None and community.is_moderator(user) and _SWITCH[kind](user)


def upload_byte_limit(kind: str) -> int:
    """The most bytes a file of `kind` may have: the admin's setting, or the default."""
    return int(get_setting(f'max_{kind}_upload_bytes', DEFAULT_LIMITS[kind]))


def sniff_media_mime(head: bytes, kind: str) -> str | None:
    """The type the first bytes prove, if it is one `kind` accepts. Extension and client mime are never read."""
    if len(head) >= 12 and head[4:8] == b'ftyp':
        brand = head[8:12]
        if brand in _AUDIO_BRANDS:
            mime = 'audio/mp4'
        elif brand == b'qt  ':
            mime = 'video/quicktime'
        else:
            mime = 'video/mp4'
    elif head[:4] == b'\x1a\x45\xdf\xa3':
        mime = 'video/webm' if b'webm' in head[:SNIFF_BYTES] else None
    elif head[:4] == b'OggS':
        mime = 'audio/ogg'
    elif head[:3] == b'ID3' or (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        mime = 'audio/mpeg'
    else:
        mime = None
    if mime is None or not mime.startswith(kind + '/'):
        return None
    return mime


def with_media(post, **fields) -> None:
    """Update fields of the post's media record, keeping the others; the caller commits."""
    extensions = dict(post.extensions) if isinstance(post.extensions, dict) else {}
    extensions['media'] = {**(media_of(post) or {}), **fields}
    post.extensions = extensions   # new dicts: db.JSON does not track in-place changes


def episode_of(post) -> dict:
    """The episode fields of `post`, or {}."""
    podcast = (post.extensions or {}).get('podcast') if isinstance(post.extensions, dict) else None
    return dict(podcast) if isinstance(podcast, dict) else {}


def with_episode(post, episode_number, season, explicit) -> None:
    """Store the episode fields, keeping every other key, such as the Castopod `credits`."""
    podcast = {key: value for key, value in episode_of(post).items() if key not in ('episode_number', 'season')}
    if episode_number is not None:
        podcast['episode_number'] = episode_number
    if season is not None:
        podcast['season'] = season
    podcast['explicit'] = bool(explicit)
    extensions = dict(post.extensions) if isinstance(post.extensions, dict) else {}
    extensions['podcast'] = podcast
    post.extensions = extensions   # a new dict: db.JSON does not track in-place changes


def episode_form_wanted(community, post=None) -> bool:
    """The episode fields belong on a podcast community's audio upload, and on the edit of one."""
    if community.kind != COMMUNITY_KIND_PODCAST or not community.is_local():
        return False
    if post is None:
        return True
    return str((media_of(post) or {}).get('mime', '')).startswith('audio/')


def uploaded_size(uploaded_file) -> int:
    """The exact size of a parsed upload, read from its stream without loading it."""
    stream = uploaded_file.stream
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(0)
    return size


def store_uploaded_media(post, uploaded_file, kind) -> str | None:
    """Store an upload as `post`'s media and leave the post processing.

    Returns the refusal to show the uploader, or None once the file is stored. Nothing is written before both
    checks pass: the first bytes must prove a type `kind` accepts, and the size must be within its limit.
    """
    stream = uploaded_file.stream
    stream.seek(0)
    mime = sniff_media_mime(stream.read(SNIFF_BYTES), kind)
    if mime is None:
        return f'This is not a supported {kind} file.'
    size = uploaded_size(uploaded_file)
    if size > upload_byte_limit(kind):   # the request cap includes form slack; this is the exact limit
        return f'This {kind} file is too large.'
    name = gibberish(15)
    directory = f'{MEDIA_DIRECTORY}/{name[0:2]}/{name[2:4]}'
    ensure_directory_exists(directory)
    path = f'{directory}/{name}{MEDIA_EXT[mime]}'
    with open(path, 'wb') as out:
        shutil.copyfileobj(stream, out, COPY_CHUNK)
    post.stored_media_path = path   # not a column: make_post removes exactly this file if the create then fails
    post.url = f"{federation_base(post)}{served_path(path)}"   # on the uploader's (the author's) domain
    post.status = POST_STATUS_PROCESSING
    with_media(post, status='processing', uuid=str(uuid.uuid4()), mime=mime, bytes=size)
    if kind == MEDIA_KIND_AUDIO:
        post.extensions = {**post.extensions, 'media_type': 'audio'}   # the shape inbound Audio gets
    return None


def queue_probe(post_id) -> None:
    """Hand a stored upload to probe_media on the background queue."""
    task_selector('probe_media', post_id=post_id)


# A picture for a video post that came without one: the task is video_thumbnail (app/shared/tasks/media.py); these say
# which posts want one, cheaply, before anything is queued.
YOUTUBE_HOSTS = {'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtube.com', 'youtu.be'}   # fixup_url's hosts
YOUTUBE_ID = re.compile(r'[A-Za-z0-9_-]{11}')
YOUTUBE_THUMBNAIL = 'https://img.youtube.com/vi/{}/hqdefault.jpg'


def youtube_thumbnail_url(post) -> str | None:
    """img.youtube.com's thumbnail of a YouTube video link, or None for any other URL or a malformed video id."""
    try:
        host = urlparse(post.url or '').hostname
    except ValueError:   # a peer's url urllib cannot read: no host
        return None
    if host not in YOUTUBE_HOSTS:
        return None
    video_id = post.youtube_video_id()
    return YOUTUBE_THUMBNAIL.format(video_id) if YOUTUBE_ID.fullmatch(video_id) else None


def video_thumbnails_enabled() -> bool:
    """Only while remote images are copied here: with that off, nothing is fetched for a picture."""
    return bool(get_setting('cache_remote_images_locally', True))


NEW, COPY, FRAME = 'new', 'copy', 'frame'   # what video_thumbnail does for a post: video_thumbnail_kind


def video_thumbnail_kind(post) -> str | None:
    """What a video post needs for a picture of its own, or None. NEW: it has none, and its URL is a YouTube video or a
    video file. COPY: its peer's picture is not copied here yet; new_post leaves a video post's picture to this. FRAME:
    its picture is the video file itself (a loops.video link), which needs a frame for its thumbnail. Never an upload:
    probe_media makes its thumbnail, and its URL names a file of ours."""
    if post.type != POST_TYPE_VIDEO or post.deleted or not post.url or media_of(post) is not None:
        return None
    image = post.image
    if image is None:
        return NEW if youtube_thumbnail_url(post) is not None or is_video_url(post.url) else None
    if image.thumbnail_path or image.local_copy_failed or not (image.source_url or '').startswith('http'):
        return None
    return FRAME if is_video_url(image.source_url) else COPY


def wants_video_thumbnail(post) -> bool:
    """Whether a post needs video_thumbnail to make its picture."""
    return video_thumbnail_kind(post) is not None


def queue_video_thumbnail(post) -> None:
    """Hand a committed video post that needs a picture of its own to video_thumbnail on the background queue."""
    if video_thumbnails_enabled() and wants_video_thumbnail(post):
        task_selector('video_thumbnail', post_id=post.id)
