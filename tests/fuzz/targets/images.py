"""Property checks for image decode: Pillow over a user's upload or a peer's image, and the C2PA manifest reader.

The upload, icon and banner, and remote thumbnail checks repeat decode steps that are inline in production, on BytesIO
with the production helpers and allowlists; a selector byte at the front of their input picks the MEDIA_IMAGE_*FORMAT
settings and the file extension. The other checks call the production function. No database, no network, no files.

While an image is opened or decoded, an exception raised from Pillow's or pillow_heif's own code is a refusal. Its type
says little: load() raises SyntaxError for a broken PNG, and the AVIF plugin RuntimeError for a damaged AVIF. So a
refusal is judged by where it was raised (_refused), and an exception from the app's own code is a finding. In the later
steps any exception is a finding. The remote thumbnail check takes any exception as a refusal.

app/__init__.py makes Pillow refuse images over IMAGE_PIXEL_CAP at the header; every input image is held to
that (_within_cap). Nothing bounds the frames get_new_frames walks, each a full-canvas paste, so scale_gif skips
inputs over MAX_FRAMES instead of judging them.

HEIF is registered at import, because in production the first such upload registers it for the life of the worker. The
full plugin list is loaded too.
"""

import io
import os

import PIL
from PIL import Image, ImageOps
import pillow_heif
from pillow_heif import register_heif_opener

from app.community.util import allowed_extensions
from app.constants import IMAGE_PIXEL_CAP, REMOTE_THUMBNAIL_PIXEL_CAP
from app.utils import IMAGE_METADATA_KEYS, allowed_thumbnail_extensions, inspect_image_c2pa, \
    refuse_over_remote_thumbnail_cap, save_image_without_metadata, scale_gif, to_srgb
from config import Config
from tests.fuzz.targets._target import Target

register_heif_opener()
# Every plugin now, not on the first unknown format: run_campaign imports this module inside
# atheris.instrument_imports, and only a module imported there is instrumented.
Image.init()

PILLOW_PACKAGES = tuple(os.path.dirname(module.__file__) + os.sep for module in (PIL, pillow_heif))

# A longer input says nothing about the codecs that a shorter one does not.
MAX_INPUT = 64 * 1024

MAX_DIMENSION = Config.MEDIA_IMAGE_MAX_DIMENSION

# Unset keeps the upload's own format.
FORMATS = ('', 'JPEG', 'WEBP', 'PNG', 'AVIF')

# '.svg' and '.gif' never reach the still-image sequences. '.mpo' is saved by Pillow's MPO writer, which writes JPEG,
# so it is converted to RGB as '.jpg' is.
UPLOAD_EXTENSIONS = tuple(ext for ext in allowed_extensions if ext not in ('.svg', '.gif'))
RGB_EXTENSIONS = ['.jpg', '.jpeg', '.mpo']
THUMBNAIL_EXTENSIONS = tuple(ext for ext in allowed_thumbnail_extensions if ext != '.svg') + ('.img',)


def accepted_format(img) -> bool:
    """The format check of open_uploaded_image: the format Pillow read is one the extension list names.

    Pillow says HEIF for a .heic file.
    """
    return '.' + img.format.lower() in allowed_extensions or (img.format == 'HEIF' and '.heic' in allowed_extensions)


def icon_format_allowed(img) -> bool:
    """The format check of open_upload_image, which the icon and banner paths go through."""
    return ('.heic' if img.format == 'HEIF' else '.' + img.format.lower()) in allowed_extensions


ACCEPTED_FORMATS = frozenset(ext[1:].upper() for ext in allowed_extensions) | {'HEIF'}


def _within_cap(img):
    """img, after asserting it is within IMAGE_PIXEL_CAP; Pillow should have refused a larger one."""
    assert img.width * img.height <= IMAGE_PIXEL_CAP, f'Pillow let {img.size} through, over {IMAGE_PIXEL_CAP} pixels'
    return img


def _open(data: bytes):
    """Image.open as production calls it, held to the pixel cap."""
    return _within_cap(Image.open(io.BytesIO(data)))


def _open_loaded(data: bytes):
    """_open, then the decode, which may learn a larger size than the header gave."""
    img = _open(data)
    img.load()
    return _within_cap(img)


def raised_by_pillow(exc: BaseException) -> bool:
    """Whether `exc` was raised from Pillow's or a plugin's own code, by the innermost frame of its traceback."""
    tb = exc.__traceback__
    while tb.tb_next is not None:
        tb = tb.tb_next
    return tb.tb_frame.f_code.co_filename.startswith(PILLOW_PACKAGES)


def _refused(step, *args):
    """step(*args), or None when Pillow refuses. A failed assertion or the app's own exception propagates."""
    try:
        return step(*args)
    except AssertionError:
        raise
    except Exception as exc:
        if raised_by_pillow(exc):
            return None
        raise


def _save(img, fmt: str, quality=None) -> bytes:
    """Save as the production paths do, into memory."""
    buffer = io.BytesIO()
    kwargs = {'quality': quality} if quality else {}
    save_image_without_metadata(img, buffer, format=fmt, optimize=True, **kwargs)
    return buffer.getvalue()


def _format_of(ext: str) -> str:
    """The format Pillow picks from the extension when none is given."""
    return Image.registered_extensions()[ext]


def _assert_saved(saved: bytes, fmt: str, size, label: str) -> None:
    """The stored output reopens at the format and size it was saved at, with no EXIF and no XMP.

    That metadata would publish the uploader's GPS position. A malformed block could also make pillow_avif raise, or
    write an AVIF that Pillow cannot reopen.
    """
    reopened = Image.open(io.BytesIO(saved))
    expected = 'JPEG' if fmt == 'MPO' else fmt
    assert reopened.format == expected, f'{label}: saved as {fmt}, reopened as {reopened.format}'
    assert reopened.size == size, f'{label}: saved at {size}, reopened at {reopened.size}'
    carried = [key for key in IMAGE_METADATA_KEYS if reopened.info.get(key)]  # pillow_heif reads 'exif': None
    assert not carried, f'{label}: saved as {fmt}, carries {carried}'


def _fits(img, box, label: str) -> None:
    """Assert `img` is non-empty and fits `box`."""
    assert 1 <= img.width <= box[0] and 1 <= img.height <= box[1], f'{label}: {img.size} does not fit {box}'


def _open_uploaded_image(image: bytes):
    """open_uploaded_image (app/shared/upload.py) on BytesIO; None for its 'filetype not allowed'.

    Run it under _refused, because production catches what Pillow raises here but not in the steps after it.
    """
    img = _open(image)
    if not accepted_format(img):
        return None
    img.load()
    return _within_cap(img)


def check_upload_decode(data: bytes) -> None:
    """The process_upload and edit_post sequences: once the format check passes, nothing may raise.

    Selector byte: bit 0 edit_post (else process_upload), bits 1-3 MEDIA_IMAGE_FORMAT, bits 4-7 extension.
    """
    data = data[:MAX_INPUT]
    if not data:
        return
    selector, image = data[0], data[1:]
    srgb = bool(selector & 1)
    image_format = FORMATS[(selector >> 1 & 7) % len(FORMATS)]
    ext = UPLOAD_EXTENSIONS[(selector >> 4) % len(UPLOAD_EXTENSIONS)]

    img = _refused(_open_uploaded_image, image)
    if img is None:
        return
    assert img.format in ACCEPTED_FORMATS, f'the format check let {img.format} through'
    img = ImageOps.exif_transpose(img)
    rgb = image_format == 'JPEG' or ext in RGB_EXTENSIONS
    if srgb and rgb:  # process_upload converts its JPEG arm plainly
        img = to_srgb(img)
    else:
        img = img.convert('RGB' if rgb else 'RGBA')
    img.thumbnail((MAX_DIMENSION, MAX_DIMENSION), resample=Image.LANCZOS)
    assert img.mode == ('RGB' if rgb else 'RGBA'), f'{ext} with format {image_format!r} came out {img.mode}'
    _fits(img, (MAX_DIMENSION, MAX_DIMENSION), 'upload')
    fmt = image_format.upper() if image_format else _format_of(ext)
    _assert_saved(_save(img, fmt, Config.MEDIA_IMAGE_QUALITY), fmt, img.size, 'upload')


class _NamedBuffer(io.BytesIO):
    """A BytesIO with a file name, from which scale_gif's save picks the format as it does from production's path."""
    name = 'fuzz.gif'


def _open_upload_image(image: bytes, every_frame: bool):
    """open_upload_image (app/community/util.py) on BytesIO; None for its 400. The GIF arm decodes every frame.

    Run it under _refused, because production answers 400 for whatever Pillow raises here. Of the steps after it, only
    the GIF resize (_icon_gif) is guarded like that.
    """
    img = _open(image)
    if not icon_format_allowed(img):
        return None
    for frame in range(getattr(img, 'n_frames', 1) if every_frame else 1):
        img.seek(frame)
        img.load()
        _within_cap(img)
    img.seek(0)
    return img


def _icon_gif(image: bytes, img):
    """save_icon_file's animated-GIF arm, for any bytes under a .gif name.

    Run it under _refused: Pillow can decode a GIF it cannot write back, and production catches that.
    """
    if img.width > 250 or img.height > 250:
        scaled = _NamedBuffer()
        scale_gif(io.BytesIO(image), (250, 250), scaled)
        img = Image.open(io.BytesIO(scaled.getvalue()))
        image = scaled.getvalue()
    _fits(img, (250, 250), 'gif icon')
    thumbnail = _NamedBuffer()
    scale_gif(io.BytesIO(image), (40, 40), thumbnail)
    _fits(Image.open(io.BytesIO(thumbnail.getvalue())), (40, 40), 'gif icon thumbnail')


def _two_sizes(img, ext, image_format, thumbnail_format, box, thumbnail_box, label):
    """The resize-and-thumbnail tail that save_icon_file and save_banner_file share."""
    if img.width > box[0] or img.height > box[1] or image_format or thumbnail_format:
        img = img.convert('RGB' if (image_format == 'JPEG' or ext in RGB_EXTENSIONS) else 'RGBA')
        img.thumbnail(box, resample=Image.LANCZOS)
        fmt = image_format.upper() if image_format else _format_of(ext)
        _assert_saved(_save(img, fmt, Config.MEDIA_IMAGE_QUALITY), fmt, img.size, label)
        _fits(img, box, label)
    img = img.convert('RGB' if thumbnail_format == 'JPEG' else 'RGBA')
    img.thumbnail(thumbnail_box, resample=Image.LANCZOS)
    fmt = thumbnail_format.upper() if thumbnail_format else 'WEBP'  # the path is '<name>_thumbnail.webp'
    _assert_saved(_save(img, fmt, Config.MEDIA_IMAGE_THUMBNAIL_QUALITY), fmt, img.size, label + ' thumbnail')
    _fits(img, thumbnail_box, label + ' thumbnail')


def check_icon_banner_decode(data: bytes) -> None:
    """save_icon_file's still and GIF arms, and save_banner_file, which differs from the still arm only in its caps.

    Selector byte: bits 0-1 the path (icon still, icon GIF, banner, banner), bits 2-4 MEDIA_IMAGE_FORMAT, bit 5 WEBP
    thumbnails (the default; else as MEDIA_IMAGE_FORMAT), bits 6-7 the extension.
    """
    data = data[:MAX_INPUT]
    if not data:
        return
    selector, image = data[0], data[1:]
    path = selector & 3
    image_format = FORMATS[(selector >> 2 & 7) % len(FORMATS)]
    thumbnail_format = 'WEBP' if selector & 32 else FORMATS[(selector >> 2 & 7) % len(FORMATS)]
    ext = UPLOAD_EXTENSIONS[(selector >> 6) % len(UPLOAD_EXTENSIONS)]
    img = _refused(_open_upload_image, image, path == 1)
    if img is None:
        return
    assert img.format in ACCEPTED_FORMATS, f'open_upload_image let {img.format} through'
    if path == 1:
        _refused(_icon_gif, image, img)
        return
    img = ImageOps.exif_transpose(img)
    if path == 0:
        _two_sizes(img, ext, image_format, thumbnail_format, (250, 250), (40, 40), 'icon')
    else:
        _two_sizes(img, ext, image_format, thumbnail_format, (1600, 600), (878, 500), 'banner')


def check_remote_thumbnail_decode(data: bytes) -> None:
    """url_to_thumbnail_file's resize: nothing over the remote pixel cap is thumbnailed, and what survives is sound.

    Production drops the thumbnail on any exception, so any exception is a refusal here. Selector byte: bits 0-2
    MEDIA_IMAGE_MEDIUM_FORMAT, bits 3-7 the extension the content type mapped to.
    """
    data = data[:MAX_INPUT]
    if not data:
        return
    selector, image = data[0], data[1:]
    medium_format = FORMATS[(selector & 7) % len(FORMATS)]
    final_ext = THUMBNAIL_EXTENSIONS[(selector >> 3) % len(THUMBNAIL_EXTENSIONS)]
    try:
        with _open(image) as img:
            refuse_over_remote_thumbnail_cap(img)
            frames = getattr(img, 'n_frames', 1)
            img = ImageOps.exif_transpose(img)
            rgb = medium_format == 'JPEG' or final_ext in ['.jpg', '.jpeg']
            img = _within_cap(img.convert('RGB' if rgb else 'RGBA'))
            fmt = medium_format.upper() if medium_format else _format_of(final_ext)
            sizes = []
            for box in ((170, 170), (512, 512)):
                copy = img.copy()
                copy.thumbnail(box, resample=Image.LANCZOS)
                sizes.append((copy, box, _save(copy, fmt, Config.MEDIA_IMAGE_MEDIUM_QUALITY)))
    except AssertionError:
        raise
    except Exception:
        return
    assert img.width * img.height * frames <= REMOTE_THUMBNAIL_PIXEL_CAP, \
        f'{img.size} x {frames} frames thumbnailed, over {REMOTE_THUMBNAIL_PIXEL_CAP} pixels'
    for copy, box, saved in sizes:
        assert copy.mode == ('RGB' if rgb else 'RGBA'), f'{final_ext}/{medium_format!r} thumbnail is {copy.mode}'
        _fits(copy, box, f'remote {box[0]} thumbnail')
        _assert_saved(saved, fmt, copy.size, f'remote {box[0]} thumbnail')


def check_to_srgb(data: bytes) -> None:
    """to_srgb gives RGB at the same size and never raises, whatever the ICC profile.

    Selector byte: bit 0 replaces the profile with the next field's bytes (a two-byte length, then that many bytes).
    """
    data = data[:MAX_INPUT]
    if not data:
        return
    selector, rest = data[0], data[1:]
    icc = None
    if selector & 1:
        length = int.from_bytes(rest[:2], 'big')
        icc, rest = rest[2:2 + length], rest[2 + length:]
    img = _refused(_open_loaded, rest)
    if img is None:
        return
    if icc is not None:
        img.info['icc_profile'] = icc
    out = to_srgb(img)
    assert out.mode == 'RGB', f'to_srgb gave {out.mode} for {img.mode}'
    assert out.size == img.size, f'to_srgb changed {img.size} to {out.size}'


MAX_FRAMES = 1000


def _scale(image: bytes, scale):
    """(frames in the input, the scaled image reopened), or None for an input with too many frames."""
    source = _open(image)
    frames = getattr(source, 'n_frames', 1)
    # get_new_frames does one paste and one thumbnail per frame, so more frames are skipped, not judged.
    if frames > MAX_FRAMES:
        return None
    scaled = _NamedBuffer()
    scale_gif(io.BytesIO(image), scale, scaled)
    return frames, Image.open(io.BytesIO(scaled.getvalue()))


def check_scale_gif(data: bytes) -> None:
    """The scaled animation fits the scale and gains no frames.

    It may be larger in bytes: full RGBA frames often outweigh a delta-coded GIF. Selector byte: the scale, 1-256.
    """
    data = data[:MAX_INPUT]
    if not data:
        return
    scale = (data[0] + 1, data[0] + 1)
    result = _refused(_scale, data[1:], scale)
    if result is None:
        return
    frames, out = result
    out_frames = getattr(out, 'n_frames', 1)
    # save_new_gif may merge identical consecutive frames, as Pillow does, but never adds one.
    assert 1 <= out_frames <= frames, f'{frames} frames in, {out_frames} out'
    _fits(out, scale, 'scaled gif')


_SIGNATURES = ((b'\xff\xd8', 'jpeg'), (b'\x89PNG', 'png'), (b'RIFF', 'riff'), (b'GIF8', 'gif'), (b'II*\x00', 'tiff'),
               (b'MM\x00*', 'tiff'), (b'<svg', 'svg'), (b'<?xml', 'svg'), (b'ID3', 'mp3'))


def _c2pa_shape(mimetype: str, body: bytes) -> tuple:
    """Which signature the body starts with and which family the mimetype names, by branches the campaign can see.

    The c2pa reader is native, so atheris has no coverage inside it. Branching here on what the reader dispatches on
    keeps a seed of each format in the corpus.
    """
    for signature, name in _SIGNATURES:
        if body.startswith(signature):
            break
    else:
        name = 'other' if body[4:8] not in (b'ftyp', b'jumb') else body[4:8].decode()
    family = mimetype.partition('/')[0]
    if family == 'image':
        subtype = mimetype.partition('/')[2].partition(';')[0]
    elif family in ('video', 'audio', 'application'):
        subtype = family
    else:
        subtype = ''
    return name, subtype


def check_c2pa_inspect(data: bytes) -> None:
    """inspect_image_c2pa returns its documented dict for any bytes and mimetype, and raises nothing.

    A Rust panic would surface as a BaseException, which its `except Exception` misses. The first field is the
    mimetype; the rest is the file.
    """
    data = data[:MAX_INPUT]
    length = int.from_bytes(data[:2], 'big')
    mimetype = data[2:2 + length].decode('utf-8', errors='replace')
    body = data[2 + length:]
    _c2pa_shape(mimetype, body)
    result = inspect_image_c2pa(body, mimetype)
    assert isinstance(result, dict) and list(result) == ['c2pa'], f'{result!r:.300}'
    c2pa = result['c2pa']
    assert isinstance(c2pa, dict) and list(c2pa) == ['present', 'ai_generated', 'creator', 'software'], f'{c2pa!r:.300}'
    assert isinstance(c2pa['present'], bool) and isinstance(c2pa['ai_generated'], bool), f'{c2pa!r:.300}'
    assert c2pa['creator'] is None or isinstance(c2pa['creator'], str), f'creator {c2pa["creator"]!r:.300}'
    assert c2pa['software'] is None, f'software {c2pa["software"]!r:.300}'
    assert not c2pa['ai_generated'] or c2pa['present'], 'AI-generated without a manifest'


# Budgets are about ten times the slowest committed seed, so a decompression bomb that Pillow lets through comes out of
# a campaign as a timeout artifact. remote_thumbnail_decode's instead covers the slowest image its cap lets through,
# and would still fail one well over it.
TARGETS = [
    Target(name='upload_decode', check=check_upload_decode, surface='images', budget_ms=500, needs_app=False),
    Target(name='icon_banner_decode', check=check_icon_banner_decode, surface='images', budget_ms=200,
           needs_app=False),
    Target(name='remote_thumbnail_decode', check=check_remote_thumbnail_decode, surface='images', budget_ms=1200,
           needs_app=False),
    Target(name='to_srgb', check=check_to_srgb, surface='images', budget_ms=200, needs_app=False),
    Target(name='scale_gif', check=check_scale_gif, surface='images', budget_ms=200, needs_app=False),
    Target(name='c2pa_inspect', check=check_c2pa_inspect, surface='images', budget_ms=50, needs_app=False),
]
