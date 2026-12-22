"""What an owner's C2S read names of pictures, people and media (spec 2026-12-21-c2s-media-design §5): a picture only
as this server's copy, on the owner's domain, else not at all (M2); an author inline (M3); people and communities with
only our copies (M4); our own videos and episodes with their files (M5). Loading a picture from another server would
tell that server the reader's address, and a client cannot tell a copy from an original by its address."""
from urllib.parse import urlsplit

from app.constants import POST_TYPE_IMAGE
from app.federation_urls import owner_domain
from app.model_helpers import guess_mime_type
from app.models import File, is_hosted_url, media_of
from app.storefront import domain_base_url

# What a read's attachment holds a picture as (the image post's Image, a gallery's or a message's Documents)
_PICTURE_TYPES = ('Image', 'Document')
# PeerTube keeps a MOV as mp4 (app.activitypub.serializers.peertube.LINK_MIME); a client asks the same of a Document
_FILE_MIME = {'video/quicktime': 'video/mp4'}


def reader_base(owner) -> str:
    """The origin the owner's client reads from: their own domain's."""
    return domain_base_url(owner_domain(owner))


def copy_url(file: File | None, base: str) -> str | None:
    """This server's copy of the picture `file`, named under `base` when it is a path of ours, or None (M2). A copy in
    our media storage elsewhere keeps its own address, as T7's `preview` does."""
    if file is None:
        return None
    url = file.poster_url(base=base)
    if not url:
        return None
    if is_hosted_url(url) and not url.startswith(base + '/'):   # ours on a sister domain: the owner's names it too
        parts = urlsplit(url)
        return f'{base}{parts.path}'
    return url


def reader_image(file: File | None, base: str) -> dict | None:
    url = copy_url(file, base)
    return {'type': 'Image', 'url': url} if url else None


def _is_picture(attachment) -> bool:
    if not isinstance(attachment, dict) or attachment.get('type') not in _PICTURE_TYPES:
        return False
    return attachment['type'] == 'Image' or str(attachment.get('mediaType', '')).startswith('image/')


def reader_attachments(attachments, files: list, base: str) -> list:
    """`attachments` with each picture, the n-th of them `files[n]`, named as our copy or dropped; the rest kept in
    order (M2). When the pictures and `files` do not pair up, every picture is dropped: one could be another
    server's."""
    pictures = [attachment for attachment in attachments if _is_picture(attachment)]
    paired = len(pictures) == len(files)
    kept, n = [], 0
    for attachment in attachments:
        if not _is_picture(attachment):
            kept.append(attachment)
            continue
        file, n = (files[n] if paired else None), n + 1
        url = copy_url(file, base)
        if url is None:
            continue
        copy = {**attachment, 'url': url}
        mime = guess_mime_type(urlsplit(url).path)
        if mime.startswith('image/'):
            copy['mediaType'] = mime
        else:
            copy.pop('mediaType', None)
        kept.append(copy)
    return kept


def person_inline(person, base: str):
    """`person` as an embedded actor (M3), or its address when it is deleted."""
    if person is None:
        return None
    if getattr(person, 'deleted', False):
        return person.public_url()
    inline = {'type': 'Service' if getattr(person, 'bot', False) else 'Person', 'id': person.public_url(),
              'preferredUsername': person.user_name}
    if person.title:
        inline['name'] = person.title
    if (icon := reader_image(person.avatar if person.avatar_id is not None else None, base)) is not None:
        inline['icon'] = icon
    return inline


def _positive_int(value) -> bool:
    return type(value) is int and value > 0


def _our_file(url) -> bool:
    if not isinstance(url, str) or not is_hosted_url(url):
        return False
    parts = urlsplit(url)
    return parts.path.startswith('/static/media/') and '..' not in parts.path and not parts.query and not parts.fragment


def media_document(post, base: str) -> dict | None:
    """The file of a video or audio upload this server stores, ready to play (M5), or None."""
    media = media_of(post)
    if media is None or media.get('status') != 'ready':
        return None
    mime = str(media.get('mime', ''))
    if not (mime.startswith('video/') or mime.startswith('audio/')) or not _our_file(post.url):
        return None
    document = {'type': 'Document', 'mediaType': _FILE_MIME.get(mime, mime), 'url': f'{base}{urlsplit(post.url).path}'}
    for key in ('width', 'height'):
        if _positive_int(media.get(key)):
            document[key] = media[key]
    if _positive_int(media.get('duration_s')):
        document['duration'] = f"PT{media['duration_s']}S"
    return document


def _attached_files(post) -> list:
    """The files a post's pictures were rendered from, in their order: an image post's one image (`post_to_page`
    names it whatever its source), else the album's that have an address (`gallery_documents`, `note_attachments`)."""
    if post.type == POST_TYPE_IMAGE:
        return [post.image] if post.image is not None else []
    return [file for file in post.album_images() if file.source_url]


def for_reader(activity: dict, obj, owner) -> dict:
    """`activity`, the Create of the post or comment `obj` as `owner` reads it, with its object's pictures, author and
    media as M2, M3 and M5 say."""
    base = reader_base(owner)
    document = activity['object']
    post = getattr(obj, 'post', None) or obj   # a comment's post is never its pictures' source
    is_post = post is obj
    if 'image' in document:
        image = reader_image(post.image if is_post and post.image_id is not None else None, base)
        if image is None:
            del document['image']
        else:
            document['image'] = image
    if isinstance(document.get('attachment'), list):
        files = _attached_files(post) if is_post else []
        kept = reader_attachments(document['attachment'], files, base)
        if kept or not document['attachment']:
            document['attachment'] = kept
        else:   # every one was a picture held elsewhere
            del document['attachment']
    if obj.author is not None and not obj.author.deleted:
        document['attributedTo'] = person_inline(obj.author, base)
    if is_post and (file := media_document(post, base)) is not None:
        named = {entry.get('url') for entry in document.get('attachment', []) if isinstance(entry, dict)}
        if file['url'] not in named:
            document.setdefault('attachment', []).append(file)
    return activity
