"""The smaller sizes made of a post's or an actor's image."""
import boto3
import os
import pytesseract
import sys
from PIL import Image, ImageOps
from flask import current_app
from io import BytesIO
from random import randint
from sqlalchemy import text
from urllib.parse import parse_qs, urlparse

from app.constants import NOTIF_REPORT
from app.domain_config import any_domain
from app.extensions import celery
from app.models import File, Notification, Post
from app.utils import OverRemoteThumbnailCap, ensure_directory_exists, get_request, get_task_session, gibberish, guess_mime_type, \
    inspect_image_c2pa, patch_db_session, refuse_over_remote_thumbnail_cap, save_image_without_metadata, \
    store_files_in_s3, to_srgb
from app.capped_fetch import MEDIA_MAX_SECONDS, REMOTE_IMAGE_MAX_BYTES


def make_image_sizes(file_id, thumbnail_width=50, medium_width=120, directory='posts', toxic_community=False):
    """Download a File's `source_url` and save our own medium and thumbnail copies of it. Set a width to None to make
    none of that size. In debug mode it runs at once; otherwise a task does it after a few random seconds, so that
    servers do not all ask the origin in the same second. `toxic_community` turns on the check for imageboard
    screenshots."""
    if current_app.debug:
        make_image_sizes_async(file_id, thumbnail_width, medium_width, directory, toxic_community)
    else:
        make_image_sizes_async.apply_async(args=(file_id, thumbnail_width, medium_width, directory, toxic_community),
                                           countdown=randint(1, 10))  # noqa: S311 - a spread, not a secret. Delay by up to 10 seconds so servers do not experience a stampede of requests all in the same second


SKIPPED = 'skipped'   # an image the resizer leaves as it is, on purpose


# The name it always had: a task queued before an update is run after it.
@celery.task(name='app.activitypub.util.make_image_sizes_async')
def make_image_sizes_async(file_id, thumbnail_width, medium_width, directory, toxic_community):
    """Copy a peer's image at our sizes. When no copy came of it, other than on purpose (a GIF keeps its animation, an
    SVG needs no resizing), mark the image so feeds stop loading the original (File.local_copy_failed). An image over the
    pixel cap is logged and marked; any other error is raised after the mark, so the task is reported as failed."""
    try:
        outcome = _make_image_sizes(file_id, thumbnail_width, medium_width, directory, toxic_community)
    except OverRemoteThumbnailCap as refusal:
        current_app.logger.info('no local copy of file %s: %s', file_id, refusal)
        outcome = None
    except Exception:
        _note_no_local_copy(file_id)
        raise
    if outcome != SKIPPED:
        _note_no_local_copy(file_id)


def _note_no_local_copy(file_id) -> None:
    """Mark a remote image of which no copy was saved. One that has a copy is left alone."""
    session = get_task_session()
    try:
        session.execute(text('UPDATE "file" SET local_copy_failed = true WHERE id = :file_id AND source_url IS NOT NULL '
                             'AND file_path IS NULL AND thumbnail_path IS NULL'), {'file_id': file_id})
        session.commit()
    finally:
        session.close()


def _make_image_sizes(file_id, thumbnail_width, medium_width, directory, toxic_community):
    """The work of make_image_sizes_async: SKIPPED for an image left as it is, else None whether or not copies were made
    (the caller asks the row).

    A picture made by AI, by its C2PA record, marks its post. Copies carry no metadata, go to S3 when it is configured,
    and keep the original's format for community and user pictures.
    """
    with current_app.app_context():
        original_directory = directory
        session = get_task_session()
        try:
            with patch_db_session(session):
                file: File = session.get(File, file_id)
                if file and file.source_url:
                    if file.source_url.endswith('.gif'):    # resizing breaks a gif's animation
                        return SKIPPED
                    try:
                        # a Celery task, off the request and inbox paths: a lost thumbnail is permanent, so retry
                        source_image_response = get_request(file.source_url, max_bytes=REMOTE_IMAGE_MAX_BYTES,
                                                            max_seconds=MEDIA_MAX_SECONDS, retry=True)
                    except:  # noqa: S110 - no answer means no smaller sizes, which the caller notes
                        pass
                    else:
                        if (source_image_response.status_code == 404 or source_image_response.status_code == 500) and '/api/v3/image_proxy' in file.source_url:
                            source_image_response.close()
                            # Lemmy failed to retrieve the image, but we might have better luck with the original, whose
                            # url is the proxy's `url` parameter
                            parsed_url = urlparse(file.source_url)
                            query_params = parse_qs(parsed_url.query)
                            if 'url' in query_params:
                                url_value = query_params['url'][0]
                                source_image_response = get_request(url_value, max_bytes=REMOTE_IMAGE_MAX_BYTES,
                                                                    max_seconds=MEDIA_MAX_SECONDS, retry=True)
                            else:
                                source_image_response = None
                        if source_image_response and source_image_response.status_code == 200:
                            content_type = source_image_response.headers.get('content-type')
                            if content_type:
                                if content_type.startswith('image') or (content_type == 'application/octet-stream' and file.source_url.endswith('.avif')):
                                    source_image = source_image_response.content
                                    source_image_response.close()

                                    if directory == 'posts':
                                        if ai_image := inspect_image_c2pa(source_image, content_type):
                                            if ai_image['c2pa']['ai_generated']:
                                                session.execute(text('UPDATE "post" SET ai_generated = true WHERE image_id = :file_id AND ai_generated is false'), {
                                                    'file_id': file.id
                                                })

                                    main_part = content_type.split(';')[0]

                                    file_ext = '.' + main_part.split('/')[1].lower()
                                    file_ext = file_ext.strip()

                                    if file_ext == '.jpeg':
                                        file_ext = '.jpg'
                                    elif file_ext == '.svg+xml':
                                        return SKIPPED
                                    elif file_ext == '.octet-stream':
                                        file_ext = '.avif'

                                    new_filename = gibberish(15)

                                    if store_files_in_s3():
                                        directory = 'app/static/tmp'
                                    else:
                                        directory = f'app/static/media/{directory}/' + new_filename[0:2] + '/' + new_filename[2:4]
                                    ensure_directory_exists(directory)

                                    final_place = os.path.join(directory, new_filename + file_ext)
                                    final_place_thumbnail = os.path.join(directory, new_filename + '_thumbnail.webp')

                                    image = Image.open(BytesIO(source_image))
                                    refuse_over_remote_thumbnail_cap(image)
                                    image = ImageOps.exif_transpose(image)
                                    img_width = image.width

                                    boto3_session = None
                                    s3 = None

                                    if original_directory in ['communities', 'users']:
                                        if file_ext.lower() in ['.jpg', '.jpeg']:
                                            medium_image_format = 'JPEG'
                                            thumbnail_image_format = 'JPEG'
                                        elif file_ext.lower() == '.png':
                                            medium_image_format = 'PNG'
                                            thumbnail_image_format = 'PNG'
                                        elif file_ext.lower() == '.webp':
                                            medium_image_format = 'WEBP'
                                            thumbnail_image_format = 'WEBP'
                                        elif file_ext.lower() == '.avif':
                                            medium_image_format = 'AVIF'
                                            thumbnail_image_format = 'AVIF'
                                        else:
                                            medium_image_format = 'PNG'
                                            thumbnail_image_format = 'PNG'
                                    else:
                                        medium_image_format = current_app.config['MEDIA_IMAGE_MEDIUM_FORMAT']
                                        thumbnail_image_format = current_app.config['MEDIA_IMAGE_THUMBNAIL_FORMAT']
                                    medium_image_quality = current_app.config['MEDIA_IMAGE_MEDIUM_QUALITY']
                                    thumbnail_image_quality = current_app.config['MEDIA_IMAGE_THUMBNAIL_QUALITY']

                                    final_ext = file_ext.lower()
                                    thumbnail_ext = file_ext.lower()

                                    if medium_width:
                                        # Always set, as it is read below: an image narrower than `medium_width` takes
                                        # neither arm.
                                        medium_image = image.copy()
                                        if img_width > medium_width or medium_image_format:
                                            if (medium_image_format == 'JPEG' or final_ext in ['.jpg', '.jpeg']):
                                                medium_image = to_srgb(medium_image)
                                            else:
                                                medium_image = medium_image.convert('RGBA')
                                            medium_image.thumbnail((medium_width, sys.maxsize), resample=Image.LANCZOS)

                                        kwargs = {}
                                        if medium_image_format:
                                            kwargs['format'] = medium_image_format.upper()
                                            final_ext = '.' + medium_image_format.lower()
                                            final_place = os.path.splitext(final_place)[0] + final_ext
                                        if medium_image_quality:
                                            kwargs['quality'] = int(medium_image_quality)

                                        save_image_without_metadata(medium_image, final_place, optimize=True, **kwargs)

                                        if store_files_in_s3():
                                            content_type = guess_mime_type(final_place)
                                            extra_args = {'ContentType': content_type}
                                            if current_app.config.get('S3_STORAGE_CLASS'):
                                                extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
                                            if current_app.config.get('S3_PUBLIC_ACL'):
                                                extra_args['ACL'] = 'public-read'
                                            boto3_session = boto3.session.Session()
                                            s3 = boto3_session.client(
                                                service_name='s3',
                                                region_name=current_app.config['S3_REGION'],
                                                endpoint_url=current_app.config['S3_ENDPOINT'],
                                                aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
                                                aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
                                            )
                                            s3.upload_file(final_place, current_app.config['S3_BUCKET'],
                                                           original_directory + '/' +
                                                           new_filename[0:2] + '/' + new_filename[2:4] + '/' + new_filename + final_ext,
                                                           ExtraArgs=extra_args)
                                            os.unlink(final_place)
                                            final_place = f"https://{current_app.config['S3_PUBLIC_URL']}/{original_directory}/{new_filename[0:2]}/{new_filename[2:4]}" + \
                                                          '/' + new_filename + final_ext

                                        file.file_path = final_place
                                        file.file_written_by_us = True
                                        file.width = medium_image.width
                                        file.height = medium_image.height

                                    if thumbnail_width:
                                        thumbnail_image = image.copy()
                                        if thumbnail_image_format == 'JPEG':
                                            thumbnail_image = to_srgb(thumbnail_image)
                                        else:
                                            thumbnail_image = thumbnail_image.convert('RGBA')
                                        if img_width > thumbnail_width:
                                            thumbnail_image.thumbnail((thumbnail_width, thumbnail_width), resample=Image.LANCZOS)

                                        kwargs = {}
                                        if thumbnail_image_format:
                                            kwargs['format'] = thumbnail_image_format.upper()
                                            thumbnail_ext = '.' + thumbnail_image_format.lower()
                                            final_place_thumbnail = os.path.splitext(final_place_thumbnail)[0] + thumbnail_ext
                                        if thumbnail_image_quality:
                                            kwargs['quality'] = int(thumbnail_image_quality)

                                        save_image_without_metadata(thumbnail_image, final_place_thumbnail, optimize=True, **kwargs)

                                        if store_files_in_s3():
                                            content_type = guess_mime_type(final_place_thumbnail)
                                            extra_args = {'ContentType': content_type}
                                            if current_app.config.get('S3_STORAGE_CLASS'):
                                                extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
                                            if current_app.config.get('S3_PUBLIC_ACL'):
                                                extra_args['ACL'] = 'public-read'
                                            if boto3_session is None and s3 is None:
                                                boto3_session = boto3.session.Session()
                                                s3 = boto3_session.client(
                                                    service_name='s3',
                                                    region_name=current_app.config['S3_REGION'],
                                                    endpoint_url=current_app.config['S3_ENDPOINT'],
                                                    aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
                                                    aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
                                                )
                                            s3.upload_file(final_place_thumbnail, current_app.config['S3_BUCKET'],
                                                           original_directory + '/' +
                                                           new_filename[0:2] + '/' + new_filename[2:4] + '/' + new_filename + '_thumbnail' + thumbnail_ext,
                                                           ExtraArgs=extra_args)
                                            os.unlink(final_place_thumbnail)
                                            final_place_thumbnail = f"https://{current_app.config['S3_PUBLIC_URL']}/{original_directory}/{new_filename[0:2]}/{new_filename[2:4]}" + \
                                                                    '/' + new_filename + '_thumbnail' + thumbnail_ext
                                        file.thumbnail_path = final_place_thumbnail
                                        file.thumbnail_written_by_us = True
                                        file.thumbnail_width = thumbnail_image.width
                                        file.thumbnail_height = thumbnail_image.height

                                    if s3:
                                        s3.close()
                                    session.commit()

                                    if any_domain('enable_chan_image_filter') and toxic_community and img_width < 2000:  # images > 2000px tend to be real photos instead of 4chan screenshots.
                                        if os.environ.get('ALLOW_4CHAN', None) is None:
                                            if current_app.config['CHAN_DETECTION_ENDPOINT'] == '':
                                                try:
                                                    image_text = pytesseract.image_to_string(
                                                        Image.open(BytesIO(source_image)).convert('L'), timeout=30)
                                                except Exception:
                                                    image_text = ''
                                                if 'Anonymous' in image_text and ('No.' in image_text or ' N0' in image_text):  # chan posts usually contain the text 'Anonymous' and ' No.12345'
                                                    post = session.query(Post).filter_by(image_id=file.id).first()
                                                    targets_data = {'gen': '0',
                                                                    'post_id': post.id,
                                                                    'orig_post_title': post.title,
                                                                    'orig_post_body': post.body,
                                                                    'suspect_user_id': post.user_id,
                                                                    'suspect_user_user_name': (
                                                                        post.author.stored_link() if post.author else ''),
                                                                    }
                                                    notification = Notification(title='Review this',
                                                                                user_id=1,
                                                                                author_id=post.user_id,
                                                                                url=post.slug,
                                                                                notif_type=NOTIF_REPORT,
                                                                                subtype='post_with_suspicious_image',
                                                                                targets=targets_data)
                                                    session.add(notification)
                                                    session.commit()
                                            else:
                                                resp = get_request(f'{current_app.config["CHAN_DETECTION_ENDPOINT"]}?url={file.source_url}')
                                                result = resp.json()
                                                resp.close()
                                                if 'confidence' in result and result['confidence'] > 0.8 and result['label'] == 'greentext':
                                                    if post := session.query(Post).filter_by(image_id=file.id).first():
                                                        targets_data = {'gen': '0',
                                                                        'post_id': post.id,
                                                                        'orig_post_title': post.title,
                                                                        'orig_post_body': post.body,
                                                                        'suspect_user_id': post.user_id,
                                                                        'suspect_user_user_name': (
                                                                            post.author.stored_link() if post.author else ''),
                                                                        }
                                                        notification = Notification(title='Review this',
                                                                                    user_id=1,
                                                                                    author_id=post.user_id,
                                                                                    url=post.slug,
                                                                                    notif_type=NOTIF_REPORT,
                                                                                    subtype='post_with_suspicious_image',
                                                                                    targets=targets_data)
                                                        session.add(notification)
                                                        session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
