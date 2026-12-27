"""Where uploaded media and its renditions are stored: file names, local paths and S3 keys."""
from __future__ import annotations

import os
import re
from urllib.parse import urlparse, unquote

from flask import current_app



def served_path(value):
    """The path `value` is served at, or `value` unchanged when it is not ours.

    D1363. Two spellings of one normalisation lived in this file. `File.view_url`,
    `medium_url` and `thumbnail_url` anchor it, taking `value[4:]` when the string
    starts with the media root; seventeen places in the icon, header, avatar and
    cover methods instead rewrote every occurrence of that prefix anywhere in the
    string. Both are reached with `source_url`, which is a peer's string, so one
    File could render two different URLs depending on which method a template
    called.

    Our own generated paths cannot contain a second copy of the prefix -- the shards
    are two characters each and the filename is last -- so this is about what a peer
    can put in `source_url`, and about there being one answer rather than two.

    The seventeen sites were each an `if startswith(...) / else` pair returning the
    rewritten value or the value itself, which is exactly this function; collapsing
    them removed thirty-four lines that no test could reach separately.
    """
    if not isinstance(value, str):
        return value
    return f'/{value[4:]}' if value.startswith('app/') else value


MEDIA_ROOT = 'app/static/media'   # every file of ours a URL names is under it: uploads, icons, avatars, thumbnails
JPEG_RENDITION_ROOT = MEDIA_ROOT + '/jpeg'   # the JPEGs app/jpeg converts our WebP, AVIF and HEIC uploads to on request


def jpeg_rendition_path(file_id: int) -> str:
    """Where the JPEG of File `file_id`'s upload is cached (app/jpeg). Only that converter writes it, for that row only,
    so the row's delete removes it without asking who else names it."""
    return f'{JPEG_RENDITION_ROOT}/{file_id % 100:02d}/{file_id}.jpg'


MEDIA_DIRECTORY = 'app/static/media/posts'

# The only names store_uploaded_media writes: two shard directories that are the name's first four characters
_STORED_NAME = re.compile(r'([A-Za-z0-9]{2})/([A-Za-z0-9]{2})/([A-Za-z0-9]{15})\.(?:mp4|mov|webm|mp3|m4a|ogg)')


def media_of(post) -> dict | None:
    extensions = post.extensions if isinstance(post.extensions, dict) else {}
    media = extensions.get('media')
    return media if isinstance(media, dict) else None


# W2.1b (V3): the smaller copies of a video upload, by their short side, largest first
RENDITION_SIDES = (480, 360)

# What a file's name ends in when it is a video, lower case
VIDEO_FILE_EXTENSIONS = ('.mp4', '.webm', '.mov', '.m4v')


def rendition_name(source: str, side: int) -> str:
    """The rendition at `side` of the upload at `source` (a path, a URL or an S3 key): beside it, `<name>_<side>p.mp4`.
    Derived, never stored, so a removal never trusts a name from the record."""
    return f'{os.path.splitext(source)[0]}_{side}p.mp4'


# Owner ruling H4: an upload's HLS copies, when the admin offers HLS (app.shared.tasks.media's make_hls), in
# `<name>_hls/` beside it: a master playlist, and for each variant (the upload itself when it is H.264, then each
# rendition) a playlist and the one fragmented MP4 it plays by byte range. The names are derived, never stored, so a
# removal never trusts a name from the record.
HLS_VARIANTS = ('source',) + tuple(f'{side}p' for side in RENDITION_SIDES)
HLS_SETTING = 'video_hls'


def hls_directory(source: str) -> str:
    """The HLS copies' directory (or key prefix) of the upload at `source`: a path, a URL or an S3 key."""
    return f'{os.path.splitext(source)[0]}_hls'


def hls_master(source: str) -> str:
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
    """The object key this URL names in OUR bucket, or None if it names none.

    D1343, and the S3 half of D1324. Six places turned a URL into a key by
    `url.replace(f'https://{S3_PUBLIC_URL}/', '')` behind
    `url.startswith(f'https://{S3_PUBLIC_URL}')`, and both halves are wrong for a
    value that ARRIVES FROM A PEER. `File.source_url` does arrive from a peer --
    it is set from `request_json['object']['image']['url']` and
    `['icon'][-1]['url']`, which is what D1324 repaired for the on-disk branch of
    the same method while leaving this one alone. Measured, with
    `S3_PUBLIC_URL = cdn.example.com`:

        source_url                                     key sent to delete_objects
        https://cdn.example.com/users/victim/avatar.webp  users/victim/avatar.webp
        https://cdn.example.com.evil.test/x/y.png         the whole URL
        https://cdn.example.com/../../secret.png          ../../secret.png
        https://cdn.example.com/%2e%2e/secret.png         %2e%2e/secret.png
        https://cdn.example.com/                          '' (the empty key)

    The first line is a remote instance deleting any object in this instance's
    bucket -- another user's avatar, another community's icon -- by naming it as
    its post's image and waiting for the post to be deleted. The second is the
    prefix test having no boundary, so a host that merely STARTS with ours passed
    it.

    So: the host must EQUAL the host of `S3_PUBLIC_URL`, any path prefix in
    `S3_PUBLIC_URL` must be matched as a whole segment, the path is unquoted
    before it is read (`%2e%2e` is `..`), and a key with an empty, `.` or `..`
    segment is refused. Refusing is safe: nothing this instance wrote has such a
    key, so no legitimate delete is lost.

    Naming an object is not the same as owning it, which no URL can settle;
    `s3_object_is_referenced_elsewhere` is what answers that.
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
    # Hosts are case-insensitive, so a peer echoing the same object back in a
    # different case names the same object. Keys are NOT, so the path is left
    # exactly as it reads.
    if parsed.scheme not in ('http', 'https') or \
            parsed.netloc.lower() != base.netloc.lower():
        return None
    key = unquote(parsed.path).lstrip('/')
    prefix = unquote(base.path).strip('/')
    if prefix:
        if not key.startswith(prefix + '/'):
            return None
        key = key[len(prefix) + 1:]
    # An empty key needs no test of its own: `''.split('/')` is `['']`, and an
    # empty SEGMENT is already refused below. A separate `if not key` was here
    # and no mutant could kill it (fact 708).
    if any(segment in ('', '.', '..') for segment in key.split('/')):
        return None
    return key
