from __future__ import annotations

import os

import boto3
from PIL import Image, ImageOps
from flask import current_app
from pillow_heif import register_heif_opener
from sqlalchemy import text

from app.ap_values import _as_url
from app.extensions import db
from app.federation_urls import object_base, owner_base
from app.image_shrinker import too_large_to_store
from app.models import File, User, user_file
from app.media_paths import served_path
from app.storefront import acting_domain, canonical_link, link_on
from app.utils import gibberish, ensure_directory_exists, is_video_url, store_files_in_s3, guess_mime_type, sanitize_svg, \
    save_image_without_metadata


def open_uploaded_image(path, allowed_extensions):
    """Image.open(path), decoded, or Exception('filetype not allowed') -- with the upload removed -- for an image
    Pillow reads as a format allowed_extensions does not name, or cannot decode. Pillow reports a .heic file as 'HEIF'.

    The upload is already on disk under the media root, so a refusal must remove it. Decoded inside the try, because
    Pillow raises many types for a broken file, some naming its path on this server.
    """
    img = None
    try:
        img = Image.open(path)
        allowed = '.' + img.format.lower() in allowed_extensions or \
            (img.format == 'HEIF' and '.heic' in allowed_extensions)
        if allowed:
            img.load()
    except Exception:
        allowed = False
    if not allowed:
        if img is not None:
            img.close()
        os.unlink(path)
        raise Exception('filetype not allowed')
    return img


UPLOAD_REFUSED = 'filetype not allowed'
SVG_REFUSED = 'SVG file could not be sanitized'
UPLOAD_TOO_LARGE = 'image is too large'
# The picture types an upload may be, by its name: the C2S uploads name them by type (app.activitypub.c2s_media)
UPLOAD_IMAGE_EXTENSIONS = ('.gif', '.jpg', '.jpeg', '.png', '.webp', '.heic', '.heif', '.mpo', '.avif', '.svg')


def is_refused_upload(exc: Exception) -> bool:
    """Whether exc is process_upload's refusal of a file it will not store: an extension the list does not name, bytes
    Pillow cannot decode, reads as another format or finds over IMAGE_PIXEL_CAP, or an SVG sanitize_svg will not clean
    (SVG_REFUSED), or a picture over the size cap (UPLOAD_TOO_LARGE). The upload is already gone, so a web form flashes
    it."""
    return str(exc) in (UPLOAD_REFUSED, SVG_REFUSED, UPLOAD_TOO_LARGE)


def is_too_large_upload(exc: Exception) -> bool:
    """Whether exc refuses a picture over the size cap, for a page that says so rather than name the file's type."""
    return str(exc) == UPLOAD_TOO_LARGE


def refuse_over_image_cap(image_file) -> None:
    """Raise Exception(UPLOAD_TOO_LARGE) for a picture over the size cap that cannot be shrunk to it. Called before
    anything of it is stored, and before its name is read: a shrunk picture has another extension."""
    if too_large_to_store(image_file):
        raise Exception(UPLOAD_TOO_LARGE)


def refuse_non_http_images(icon_url, banner_url) -> None:
    """Raise an Exception naming the first of an API caller's two image URLs that is given and is not http(s).

    marshmallow does not validate the schema's "format": "url", and these URLs are fetched and shown in a bare href.
    Refused, not dropped: the caller can fix the value.
    """
    for field, value in (('icon_url', icon_url), ('banner_url', banner_url)):
        if value and _as_url(value) is None:
            raise Exception(f'{field} must be an http:// or https:// url')


def process_upload(image_file, destination='posts', user: User | None = None, owner=None):
    """Store an uploaded image and return its URL, on the domain of `owner` (an account, a community or a domain, as
    `owner_base` takes) or else of the uploading `user`, or else of the domain acting. A `user` given is the one the
    upload is counted against, in their media library and their storage quota. Raises an Exception for a refusal
    (is_refused_upload)."""
    # should have errored earlier if no upload, but just to be paranoid
    if not image_file or image_file.filename == '':
        raise Exception('file not uploaded')

    # Images only: video and audio are uploaded with a post, by moderators of media communities
    allowed_extensions = list(UPLOAD_IMAGE_EXTENSIONS)
    file_ext = os.path.splitext(image_file.filename)[1]
    if file_ext.lower() not in allowed_extensions:
        raise Exception('filetype not allowed')
    refuse_over_image_cap(image_file)
    file_ext = os.path.splitext(image_file.filename)[1]   # a shrunk picture's is its new type's

    new_filename = gibberish(15)
    # set up the storage directory
    if store_files_in_s3():
        directory = 'app/static/tmp'
    else:
        directory = 'app/static/media/' + destination + '/' + new_filename[0:2] + '/' + new_filename[2:4]
    ensure_directory_exists(directory)

    # save the file
    final_place = os.path.join(directory, new_filename + file_ext)
    image_file.seek(0)
    image_file.save(final_place)

    final_ext = file_ext.lower()  # track file extension for conversion

    # The '.svg' branch below skips the Pillow re-encode, so one that cannot be sanitized is refused (sanitize_svg has
    # already deleted it).
    if final_ext == '.svg':
        if not sanitize_svg(final_place):
            raise Exception(SVG_REFUSED)

    if file_ext.lower() in ('.heic', '.heif'):
        register_heif_opener()

    # Use environment variables to determine image max dimension, format, and quality
    image_max_dimension = current_app.config['MEDIA_IMAGE_MAX_DIMENSION']
    image_format = current_app.config['MEDIA_IMAGE_FORMAT']
    image_quality = current_app.config['MEDIA_IMAGE_QUALITY']

    if not final_place.endswith('.svg') and not final_place.endswith('.gif') and not is_video_url(final_place):
        img = open_uploaded_image(final_place, allowed_extensions)
        img = ImageOps.exif_transpose(img)
        img = img.convert('RGB' if (image_format == 'JPEG' or final_ext in ['.jpg', '.jpeg', '.mpo']) else 'RGBA')
        img.thumbnail((image_max_dimension, image_max_dimension), resample=Image.LANCZOS)

        kwargs = {}
        if image_format:
            kwargs['format'] = image_format.upper()
            final_ext = '.' + image_format.lower()
            final_place = os.path.splitext(final_place)[0] + final_ext
        if image_quality:
            kwargs['quality'] = int(image_quality)

        save_image_without_metadata(img, final_place, optimize=True, **kwargs)
    file_size = os.path.getsize(final_place)
    url = f"{owner_base(owner or user or acting_domain())}{served_path(final_place)}"

    # Move uploaded file to S3
    if store_files_in_s3():
        session = boto3.session.Session()
        extra_args = {'ContentType': guess_mime_type(final_place)}
        if current_app.config.get('S3_STORAGE_CLASS'):
            extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
        if current_app.config.get('S3_PUBLIC_ACL'):
            extra_args['ACL'] = 'public-read'
        s3 = session.client(
            service_name='s3',
            region_name=current_app.config['S3_REGION'],
            endpoint_url=current_app.config['S3_ENDPOINT'],
            aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
            aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
        )
        s3.upload_file(final_place, current_app.config['S3_BUCKET'], destination + '/' +
                       new_filename[0:2] + '/' + new_filename[2:4] + '/' + new_filename + final_ext,
                       ExtraArgs=extra_args)
        url = f"https://{current_app.config['S3_PUBLIC_URL']}/{destination}/" + \
              new_filename[0:2] + '/' + new_filename[2:4] + '/' + new_filename + final_ext
        s3.close()
        os.unlink(final_place)

    # A community or account using one of these as its picture keeps its own sized copies, so deleting it there leaves
    # them showing
    if user:
        file = File(source_url=url, file_name=os.path.basename(final_place))   # our own upload (wrote_its_source)
        db.session.add(file)
        db.session.commit()
        db.session.execute(text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:file_id, :user_id, :size)'),
                           {'file_id': file.id, 'user_id': user.id, 'size': file_size})
        db.session.commit()

    if not url:
        raise Exception('unable to process upload')

    return url


def over_storage_quota(user_id: int) -> bool:
    """Whether the uploads `user_id` holds already pass FILE_UPLOAD_QUOTA: then no upload of theirs is taken, from the
    website's media library or through the APIs."""
    used = db.session.execute(text('SELECT COALESCE(SUM(size), 0) FROM "user_file" WHERE user_id = :user_id'),
                              {'user_id': user_id}).scalar()
    return used > current_app.config['FILE_UPLOAD_QUOTA']


def process_file_delete(url: str, user_id: int, purge: bool = False) -> bool:
    """The upload `url` of the person `user_id` deleted, purged from disk for an admin's purge: whether there was one."""
    if user_id:
        # the media library sends back the storefront form it was shown; source_url is on the uploader's domain, or
        # canonical in an older row
        uploader = db.session.get(User, user_id)   # a gone account's link names the canonical spelling only
        stored = {canonical_link(url)} | ({link_on(url, object_base(uploader))} if uploader is not None else set())
        file = db.session.query(File).join(user_file).filter(user_file.c.file_id == File.id, user_file.c.user_id == user_id)\
            .filter(File.source_url.in_(stored)).first()
        if file:
            file.delete_from_disk(purge=purge)   # an admin's purge removes the file whatever else names it
            db.session.execute(text('DELETE FROM "user_file" WHERE file_id = :file_id'), {'file_id': file.id})
            db.session.delete(file)
            db.session.commit()
            return True
    return False
