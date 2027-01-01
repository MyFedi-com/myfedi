"""Turns an uploaded logo into the sizes the site serves, and removes the files it replaces."""
import os
import re
import shutil

from PIL import Image
from flask import current_app, abort
from flask_babel import _
from flask_smorest import abort as abort_with_message
from werkzeug.exceptions import HTTPException

from app.extensions import db
from app.image_shrinker import too_large_to_store
from app.models import DomainConfig
from app.utils import gibberish, ensure_directory_exists, sanitize_svg


# The logo files an upload makes, by the DomainConfig column that holds each
SITE_LOGO_FIELDS = ('logo', 'logo_180', 'logo_152', 'logo_32', 'logo_16')
LOGO_FIELDS = SITE_LOGO_FIELDS + ('logo_192', 'logo_512')

DARK_LOGO_FIELDS = ('logo_dark', 'logo_dark_152')

# The PWA manifest's icons come last
LOGO_SIZES = (('logo_180', 180), ('logo_152', 152), ('logo_32', 32), ('logo_16', 16), ('logo_512', 512),
              ('logo_192', 192))
DARK_LOGO_SIZES = (('logo_152', 152),)
LOGO_MEDIA = 'app/static/media'

# Every name `save_logo_upload` gives a file, in whatever case the extension was uploaded in. remove_superseded_logos
# deletes nothing else.
_UPLOADED_LOGO = re.compile(r'/static/media/logo_[0-9A-Za-z]{5}(_(100|180|152|32|16|192|512))?\.(png|jpe?g|webp|svg)',
                            re.IGNORECASE)


def _png_copies(directory: str, base_filename: str, file_ext: str, written: list[str],
                sizes=LOGO_SIZES) -> tuple[dict[str, str], bool]:
    """The PNG copies of the decoded upload `base_filename` + `file_ext` in `directory`: each one's URL path by field,
    and whether the upload itself is then to be removed (not when it is one of the copies). Each file's path is
    appended to `written` as soon as it is saved, so a failure part way removes exactly those."""
    logos = {}
    img = Image.open(f'{directory}/{base_filename}{file_ext}')
    if img.width > 100:
        img.thumbnail((100, 100))
        img.save(f'{directory}/{base_filename}_100.png')
        written.append(f'{directory}/{base_filename}_100.png')
        logos['logo'] = f'/static/media/{base_filename}_100.png'
        delete_original = True
    else:
        img.save(f'{directory}/{base_filename}.png')
        written.append(f'{directory}/{base_filename}.png')
        logos['logo'] = f'/static/media/{base_filename}.png'
        # For a .png upload the copy just written is the upload itself, which must stay
        delete_original = (f'{directory}/{base_filename}.png' !=
                           f'{directory}/{base_filename}{file_ext}')

    for field, size in sizes:
        img = Image.open(f'{directory}/{base_filename}{file_ext}')
        img.thumbnail((size, size))
        img.save(f'{directory}/{base_filename}_{size}.png')
        written.append(f'{directory}/{base_filename}_{size}.png')
        logos[field] = f'/static/media/{base_filename}_{size}.png'

    return logos, delete_original


def save_logo_upload(upload, directory: str, sizes=LOGO_SIZES) -> dict[str, str]:
    """Store an uploaded logo in `directory` (the served media directory, app/static/media) and make its sized PNG
    copies.

    Returns the URL path of each file, by DomainConfig column; with `sizes`, `logo` and those copies only. An SVG is
    stored as uploaded, once sanitized, with no copies: every other field is ''. It is served from the site's own
    origin, so one that cannot be sanitized is refused.

    Removes nothing a logo already occupies: the caller does, once the replacement is assigned. An upload this will not
    take (not one of the image types, an SVG that cannot be sanitized, an image Pillow cannot decode or cannot write as
    PNG) is a 400 and one over the size cap a 413, with nothing of it left on disk.
    """
    allowed_extensions = ['.jpg', '.jpeg', '.png', '.webp', '.svg']
    file_ext = os.path.splitext(upload.filename)[1]
    if file_ext.lower() not in allowed_extensions:
        abort(400)
    if too_large_to_store(upload):
        abort(413)
    file_ext = os.path.splitext(upload.filename)[1]   # a shrunk picture's is its new type's
    ensure_directory_exists(directory)

    # The original is created exclusively, so an upload that took the same base name meanwhile is never overwritten;
    # this one draws again. No other file has the base name, so the copies are this upload's own.
    while True:
        base_filename = f'logo_{gibberish(5)}'
        if any(name.startswith((f'{base_filename}.', f'{base_filename}_')) for name in os.listdir(directory)):
            continue
        try:
            with open(f'{directory}/{base_filename}{file_ext}', 'xb') as stored:
                shutil.copyfileobj(upload.stream, stored)
        except FileExistsError:
            continue
        break

    if file_ext.lower() == '.svg' and not sanitize_svg(f'{directory}/{base_filename}{file_ext}'):
        abort(400)

    # .load(), not .verify(), which reads headers only and passes a truncated image that thumbnail() would then raise on
    if file_ext.lower() != '.svg':
        try:
            Image.open(f'{directory}/{base_filename}{file_ext}').load()
        except Exception:
            os.unlink(f'{directory}/{base_filename}{file_ext}')
            abort(400)

    if file_ext.lower() == '.svg':
        return {'logo': f'/static/media/{base_filename}{file_ext}', **{field: '' for field, _size in sizes}}

    # A decodable image can still be one Pillow will not write as PNG (a CMYK JPEG)
    written = [f'{directory}/{base_filename}{file_ext}']
    try:
        logos, delete_original = _png_copies(directory, base_filename, file_ext, written, sizes)
    except Exception:
        for path in dict.fromkeys(written):
            if os.path.isfile(path):
                os.unlink(path)
        # flask_smorest's abort: the app's HTTP error handler sends the message it carries, never a description
        abort_with_message(400, message=_('That image could not be made into PNG icons. Save it as an RGB PNG or '
                                          'JPEG and upload it again.'))

    if delete_original:
        os.unlink(f'{directory}/{base_filename}{file_ext}')
    return logos


def save_dark_logo_upload(upload, directory: str) -> dict[str, str]:
    """Store an uploaded dark-mode logo as `save_logo_upload` stores a logo, with the one copy pages show: by field,
    `logo_dark` (the upload, or its 100 pixel copy) and `logo_dark_152` (what the header shows of a raster upload, ''
    for an SVG)."""
    logos = save_logo_upload(upload, directory, DARK_LOGO_SIZES)
    return {'logo_dark': logos['logo'], 'logo_dark_152': logos['logo_152']}


def save_logo_upload_after(upload, directory: str, earlier: dict[str, str]) -> dict[str, str]:
    """`save_logo_upload`, in a save that has already stored another upload, whose files by field are `earlier`: an
    upload this refuses removes those too, so a refused save leaves nothing of either on disk."""
    try:
        return save_logo_upload(upload, directory)
    except HTTPException:
        for path in earlier.values():
            if path and os.path.isfile(f'app{path}'):
                os.unlink(f'app{path}')
        raise


def _logo_paths_in_use() -> set[str]:
    """The real path of every logo file something names: every domain's configuration row, the default domain's
    included, dark logos and icons included."""
    paths = [getattr(row, field) for row in db.session.query(DomainConfig) for field in LOGO_FIELDS + DARK_LOGO_FIELDS]
    return {os.path.realpath(f'app{path}') for path in paths if path}


def remove_superseded_logos(paths: list[str | None]) -> None:
    """Unlink the files a domain's replaced or cleared logo named, once the row no longer names them. `paths` are the
    row's stored values, never anything a form posted. A file goes only when this domain's own upload wrote it:
    - its name is one `save_logo_upload` gives;
    - it is not a symlink, and with every symlink and `..` resolved it is that same name directly inside the media
      directory;
    - nothing else names it: no domain's configuration row, the default domain's and this one as saved included.
    Anything else is left where it is, and logged.
    """
    media = os.path.realpath(LOGO_MEDIA)
    in_use = _logo_paths_in_use()
    for path in paths:
        if not path:
            continue
        stored = f'app{path}'
        real = os.path.realpath(stored)
        if not _UPLOADED_LOGO.fullmatch(path) or os.path.islink(stored) or \
                real != os.path.join(media, os.path.basename(path)) or real in in_use:
            current_app.logger.info('branding: %s not removed: not a file this domain\'s logo upload alone wrote', path)
        elif os.path.isfile(stored):
            os.unlink(stored)
