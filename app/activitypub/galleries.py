"""Stores the pictures of a peer's post as its gallery."""
from __future__ import annotations

from flask import current_app

from app.activitypub.content_fields import MAX_MEDIA_URL_ENTRIES
from app.ap_values import _as_int, _as_dict, _as_url
from app.constants import POST_TYPE_GALLERY, POST_TYPE_IMAGE, POST_TYPE_LINK
from app.extensions import db
from app.models import Post, File, storable_alt_text, post_file, GALLERY_BLOCKED_WEIGHT
from app.shared.post_images import make_image_sizes
from app.url_checks import url_is_storable
from app.utils import get_setting, retrieve_image_hash, hash_matches_blocked_image


MAX_GALLERY_IMAGES = 20  # extra images kept per post; a peer chooses how many it sends


def gallery_attachments(request_json: dict, primary_urls) -> list:
    """The image attachments of a peer's object other than the post's own image.

    Pixelfed and Mastodon send an album as several `attachment` entries
    (`Document` or `Image`, `mediaType` image/*, `name` the alt text). new_post
    keeps the first as post.url/post.image; the rest are returned here, in order,
    as {'url', 'alt_text', 'width', 'height'}. Only http(s) urls are kept.

    An object with a Link attachment is a link post. One image beside it is its
    preview (Mbin) and is not an album; two or more are (Friendica), and all of
    them are returned, the Link staying post.url.
    """
    attachments = request_json['object'].get('attachment')
    if isinstance(attachments, dict):
        attachments = [attachments]
    if not isinstance(attachments, list):
        return []
    attachments = attachments[:MAX_MEDIA_URL_ENTRIES]   # a peer chooses how many it sends
    has_link = any(_as_dict(attachment).get('type') == 'Link' for attachment in attachments)
    seen = {url for url in primary_urls if url}
    found = []
    for attachment in attachments:
        attachment = _as_dict(attachment)
        if attachment.get('type') not in ('Image', 'Document'):
            continue
        url = _as_url(attachment.get('url'), 1024)
        if not url or url in seen or not url_is_storable(url):
            continue
        # No is_image_url() fallback: it HEADs the peer for an extensionless url
        media_type = attachment.get('mediaType')
        if attachment['type'] != 'Image' and not (isinstance(media_type, str) and media_type.startswith('image/')):
            continue
        seen.add(url)
        alt_text = attachment.get('name')
        found.append({'url': url,
                      'alt_text': storable_alt_text(alt_text),
                      'width': _as_int(attachment.get('width'), None),
                      'height': _as_int(attachment.get('height'), None)})
    if has_link and len(found) < 2:
        return []  # a link post with its one preview image (Mbin): the image is not an album
    return found[:MAX_GALLERY_IMAGES]


def gallery_image_is_blocked(image: dict) -> bool:
    """Whether a gallery image (an entry of gallery_attachments) matches a blocked
    image, hashing it as new_post hashes the post's own image. The hash is kept in
    image['hash'] (None when no IMAGE_HASHING_ENDPOINT is configured or the
    endpoint gave none), so an image is hashed once."""
    if 'hash' not in image:
        image['hash'] = retrieve_image_hash(image['url']) if current_app.config['IMAGE_HASHING_ENDPOINT'] else None
    return bool(image['hash']) and hash_matches_blocked_image(image['hash'])


def set_post_gallery(post: Post, request_json: dict, low_quality: bool = False, images: list = None):
    """Make `post.gallery` the album `request_json` carries, replacing what it held (spec 2026-11-01).

    An image or gallery post with two or more pictures is a gallery post (G-1) whose gallery holds every picture,
    the first being the post's image, at post_file weights 0, 1, 2, ... (G-2); with one picture it is an image post
    with no gallery. A link post keeps the images beside its link (Friendica) at weights 1, 2, ... Each image is
    sized by make_image_sizes, as the post's own image is. `images` is gallery_attachments' answer when the caller
    already has it (new_post hashes them before the post exists). An image matching a blocked image is not stored:
    new_post refuses the whole post for one, so this only drops one an Update brings, remembering its url (a
    post_file row of GALLERY_BLOCKED_WEIGHT) so an unchanged album is not rebuilt.
    """
    first_weight = 1
    if post.type in (POST_TYPE_IMAGE, POST_TYPE_GALLERY) and post.image is not None and post.image.source_url:
        if images is None:
            images = gallery_attachments(request_json, [post.url, post.image.source_url])
        if images:
            first = post.image
            images = [{'url': first.source_url, 'alt_text': first.alt_text, 'width': first.width,
                       'height': first.height, 'hash': first.hash}] + images
            post.type = POST_TYPE_GALLERY
            first_weight = 0
        else:
            post.type = POST_TYPE_IMAGE
    elif post.type == POST_TYPE_LINK:
        if images is None:
            images = gallery_attachments(request_json, [post.url, post.image.source_url if post.image else None])
    else:
        images = []

    # Rows of an earlier blocked image weigh GALLERY_BLOCKED_WEIGHT: an image in that memory is not hashed
    # again, and an album that is otherwise unchanged is left alone
    rows = db.session.execute(post_file.select().where(post_file.c.post_id == post.id)).all()
    old_files = {file.id: file for file in File.query.filter(File.id.in_([row.file_id for row in rows])).all()}
    known_blocked = {old_files[row.file_id].source_url: old_files[row.file_id]
                     for row in rows if row.weight == GALLERY_BLOCKED_WEIGHT}
    incoming_urls = {extra['url'] for extra in images}
    wanted = [extra for extra in images if extra['url'] not in known_blocked]

    # The same images in the same order (an Update editing the text, or the alt
    # text): keep the files, which are already sized and hashed
    current = post.gallery.all()
    if [file.source_url for file in current] == [extra['url'] for extra in wanted]:
        for file, extra in zip(current, wanted):
            file.alt_text = extra['alt_text']
        for url in set(known_blocked) - incoming_urls:  # no longer in the album: forget it
            forget = known_blocked[url]
            db.session.execute(post_file.delete().where(post_file.c.file_id == forget.id))
            db.session.delete(forget)
        db.session.commit()
        return

    for row in rows:
        if row.weight != GALLERY_BLOCKED_WEIGHT or old_files[row.file_id].source_url not in incoming_urls:
            db.session.execute(post_file.delete().where(post_file.c.file_id == row.file_id))
            old_files[row.file_id].delete_from_disk()
            db.session.delete(old_files[row.file_id])

    kept = []
    for extra in wanted:
        if gallery_image_is_blocked(extra):
            blocked = File(source_url=extra['url'], hash=extra['hash'])
            db.session.add(blocked)
            db.session.flush()
            db.session.execute(post_file.insert().values(post_id=post.id, file_id=blocked.id, weight=GALLERY_BLOCKED_WEIGHT))
        else:
            kept.append(extra)
    images = kept
    for weight, extra in enumerate(images, start=first_weight):
        file = File(source_url=extra['url'], alt_text=extra['alt_text'],
                    width=extra['width'], height=extra['height'], hash=extra['hash'])
        db.session.add(file)
        db.session.flush()
        db.session.execute(post_file.insert().values(post_id=post.id, file_id=file.id, weight=weight))
        if get_setting('cache_remote_images_locally', True):
            make_image_sizes(file.id, 512, 1200, 'posts', low_quality)
    post.gallery_count = len(images)
    db.session.commit()
