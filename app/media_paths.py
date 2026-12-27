"""Where uploaded media and its renditions are stored: file names, local paths and S3 keys. A rendition's name is
derived from its upload's, or for a JPEG copy from the File's id, so a removal never trusts a rendition's name stored in
a record.
"""
from __future__ import annotations

import os
import re
from urllib.parse import urlparse, unquote

from flask import current_app



def served_path(value):
    """The path `value` is served at: '/static/...' for one of our 'app/static/...' paths, or `value` unchanged when it
    is not ours. Only a leading 'app/' is read, as a peer chooses `source_url`.
    """
    if not isinstance(value, str):
        return value
    return f'/{value[4:]}' if value.startswith('app/') else value


MEDIA_ROOT = 'app/static/media'   # every file of ours a URL names is under it
JPEG_RENDITION_ROOT = MEDIA_ROOT + '/jpeg'


def jpeg_rendition_path(file_id: int) -> str:
    """Where the JPEG of File `file_id`'s upload is cached (app/jpeg). It belongs to that row only, so the row's delete
    removes it without asking who else names it."""
    return f'{JPEG_RENDITION_ROOT}/{file_id % 100:02d}/{file_id}.jpg'


MEDIA_DIRECTORY = 'app/static/media/posts'

# The only names store_uploaded_media writes: two shard directories that are the name's first four characters
_STORED_NAME = re.compile(r'([A-Za-z0-9]{2})/([A-Za-z0-9]{2})/([A-Za-z0-9]{15})\.(?:mp4|mov|webm|mp3|m4a|ogg)')


def media_of(post) -> dict | None:
    """What `post`'s `extensions` record about its uploaded media, or None. A column that holds anything else reads as
    None.
    """
    extensions = post.extensions if isinstance(post.extensions, dict) else {}
    media = extensions.get('media')
    return media if isinstance(media, dict) else None


RENDITION_SIDES = (480, 360)

VIDEO_FILE_EXTENSIONS = ('.mp4', '.webm', '.mov', '.m4v')


def rendition_name(source: str, side: int) -> str:
    """The rendition at `side` of the upload at `source` (a path, a URL or an S3 key): beside it, `<name>_<side>p.mp4`.
    Derived, never stored, so a removal never trusts a name from the record."""
    return f'{os.path.splitext(source)[0]}_{side}p.mp4'


# The upload itself when it is H.264, then each rendition: one playlist, and one fragmented MP4 it plays by byte range,
# for each
HLS_VARIANTS = ('source',) + tuple(f'{side}p' for side in RENDITION_SIDES)
HLS_SETTING = 'video_hls'


def hls_directory(source: str) -> str:
    """The HLS copies' directory (or key prefix) of the upload at `source` (a path, a URL or an S3 key), beside it: a
    master playlist and each of HLS_VARIANTS.
    """
    return f'{os.path.splitext(source)[0]}_hls'


def hls_master(source: str) -> str:
    """The master playlist of the upload at `source`, which is what a player is given."""
    return f'{hls_directory(source)}/master.m3u8'


def hls_names(source: str) -> list[str]:
    """Every file the HLS copies of the upload at `source` can be: what a removal takes away."""
    directory = hls_directory(source)
    return [hls_master(source)] + [f'{directory}/{variant}.{extension}' for variant in HLS_VARIANTS
                                   for extension in ('m3u8', 'mp4')]


def hls_of(post) -> list[dict]:
    """The HLS variants recorded for `post`'s upload, in HLS_VARIANTS' order: only well-formed entries, one per name."""
    found = (media_of(post) or {}).get('hls')
    entries = [entry for entry in found if isinstance(entry, dict)] if isinstance(found, list) else []
    by_name = {}
    for entry in entries:
        name = entry.get('name')
        if name in HLS_VARIANTS and all(type(entry.get(key)) is int and entry[key] > 0
                                        for key in ('width', 'height', 'bandwidth', 'bytes')):
            by_name[name] = {key: entry[key] for key in ('name', 'width', 'height', 'bandwidth', 'bytes')}
    return [by_name[name] for name in HLS_VARIANTS if name in by_name]


def renditions_of(post) -> list[dict]:
    """The renditions recorded for `post`'s upload, largest first: only well-formed entries, at most one per side."""
    found = (media_of(post) or {}).get('renditions')
    entries = [entry for entry in found if isinstance(entry, dict)] if isinstance(found, list) else []
    by_side = {}
    for entry in entries:
        side = entry.get('side')
        if side in RENDITION_SIDES and type(side) is int and all(
                type(entry.get(key)) is int and entry[key] > 0 for key in ('width', 'height', 'bytes')):
            by_side[side] = {'side': side, 'width': entry['width'], 'height': entry['height'], 'bytes': entry['bytes']}
    return [by_side[side] for side in RENDITION_SIDES if side in by_side]


def s3_key_from_url(url):
    """The object key this URL names in our bucket, or None if it names none.

    A peer chooses `File.source_url`, and the key may be deleted. So the host must equal S3_PUBLIC_URL's, not just start
    with it, any path prefix there must match as a whole segment, and a key with an empty, `.` or `..` segment (after
    unquoting, as `%2e%2e` is `..`) is refused.

    Naming an object is not owning it: `s3_object_is_referenced_elsewhere` answers that.
    """
    if not isinstance(url, str) or not url:
        return None
    public = current_app.config.get('S3_PUBLIC_URL') or ''
    if not public:
        return None
    base = urlparse(f'https://{public}')
    try:
        parsed = urlparse(url)
    except ValueError:   # a peer's URL such as 'https://[abc/x.png'
        return None
    if parsed.scheme not in ('http', 'https') or \
            parsed.netloc.lower() != base.netloc.lower():
        return None
    key = unquote(parsed.path).lstrip('/')
    prefix = unquote(base.path).strip('/')
    if prefix:
        if not key.startswith(prefix + '/'):
            return None
        key = key[len(prefix) + 1:]
    if any(segment in ('', '.', '..') for segment in key.split('/')):
        return None
    return key
