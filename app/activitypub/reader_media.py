"""What an owner's C2S read names of pictures, people and media (spec 2026-12-21-c2s-media-design §5): a picture only
as this server's copy, on the owner's domain, else not at all (M2); an author inline (M3); people and communities with
only our copies (M4); our own videos and episodes with their files (M5); another server's video with the address of
this server's copy of it (spec 2026-12-22-c2s-video-copies-design V2). Loading a picture from another server would
tell that server the reader's address, and a client cannot tell a copy from an original by its address."""
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from app.constants import POST_TYPE_GALLERY, POST_TYPE_IMAGE
from app.federation_urls import owner_domain
from app.model_helpers import guess_mime_type
from app.models import File, is_hosted_url
from app.media_paths import media_of
from app.storefront import domain_base_url
from app.video_copy import copy_document

# Where an attachment, or a post's object, names a picture of its own (a podcast episode's cover art is an `icon`)
_NESTED_PICTURES = ('icon', 'image', 'preview')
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


def _names_a_file(attachment: dict) -> bool:
    """Whether an attachment names a file by its `url`: anything but a `Link`, whatever its type or `mediaType` says
    (a picture whose address has no extension is guessed `application/octet-stream`)."""
    return attachment.get('type') != 'Link'


def _ours_on(url, base: str) -> str | None:
    """`url` named under `base` when it is plainly a file of our media (`_our_file`), else None."""
    return f'{base}{urlsplit(url).path}' if _our_file(url) else None


def reader_attachments(attachments, files: list, base: str, picture: dict | None = None) -> list:
    """`attachments` as M2 lets a reader have them, failing closed. A `Link` is kept. Every other entry names a file:
    when they pair up with `files` (the n-th with `files[n]`), each becomes our copy of its file or is dropped; when
    they do not, one is kept only when it is plainly a file of our own media, else dropped, since it could be
    another server's; so is an entry that is no object. A kept entry's own `icon`, `image` or `preview` becomes `picture` (our copy of the post's
    picture) or is removed."""
    attachments = [attachment for attachment in attachments if isinstance(attachment, dict)]   # a bare address: whose?
    named = [attachment for attachment in attachments if _names_a_file(attachment)]
    paired = bool(files) and len(named) == len(files)
    kept, n = [], 0
    for attachment in attachments:
        if not _names_a_file(attachment):
            entry = dict(attachment)
        else:
            if paired:
                url, n = copy_url(files[n], base), n + 1
            else:
                url = _ours_on(attachment.get('url'), base)
            if url is None:
                continue
            entry = {**attachment, 'url': url}
            if paired:
                mime = guess_mime_type(urlsplit(url).path)
                if mime.startswith('image/'):
                    entry['mediaType'] = mime
                else:
                    entry.pop('mediaType', None)
        _nested(entry, picture)
        kept.append(entry)
    return kept


def _nested(entry: dict, picture: dict | None) -> None:
    for key in _NESTED_PICTURES:
        if key in entry:
            if picture is None:
                del entry[key]
            else:
                entry[key] = dict(picture)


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
    names it whatever its source), a gallery's that have an address (`gallery_documents`, `note_attachments`)."""
    if post.type == POST_TYPE_IMAGE:
        return [post.image] if post.image is not None else []
    if post.type == POST_TYPE_GALLERY:
        return [file for file in post.album_images() if file.source_url]
    return []   # no other kind renders its pictures as attachments


def comment_pictures(comment, base: str) -> list[dict]:
    """The pictures in `comment`'s body that are plainly files of our media (`_our_file`, as M2 keeps a post's), in
    order, each once, as `Image`s named under `base` with their alt text (spec 2026-12-23-c2s-media-upload-design U8).
    Another server's never."""
    html = getattr(comment, 'body_html', None) or ''
    if '<img' not in html:
        return []
    pictures, seen = [], set()
    for tag in BeautifulSoup(html, 'html.parser').find_all('img'):
        url = _ours_on(tag.get('src'), base)
        if url is None or url in seen:
            continue
        seen.add(url)
        picture = {'type': 'Image', 'url': url}
        mime = guess_mime_type(urlsplit(url).path)
        if mime.startswith('image/'):
            picture['mediaType'] = mime
        if isinstance(tag.get('alt'), str) and tag['alt'].strip():
            picture['name'] = tag['alt'].strip()
        pictures.append(picture)
    return pictures


def for_reader(activity: dict, obj, owner) -> dict:
    """`activity`, the Create of the post or comment `obj` as `owner` reads it, with its object's pictures, author and
    media as M2, M3 and M5 say."""
    base = reader_base(owner)
    document = activity['object']
    post = getattr(obj, 'post', None) or obj   # a comment's post is never its pictures' source
    is_post = post is obj
    picture = reader_image(post.image if is_post and post.image_id is not None else None, base)
    if 'icon' in document:   # never another server's (T7's `preview` is ours already, and stays)
        if picture is None:
            del document['icon']
        else:
            document['icon'] = dict(picture)
    if 'image' in document:
        if picture is None:
            del document['image']
        else:
            document['image'] = dict(picture)
    if isinstance(document.get('attachment'), list):
        files = _attached_files(post) if is_post else []
        kept = reader_attachments(document['attachment'], files, base, picture)
        if kept or not document['attachment']:
            document['attachment'] = kept
        else:   # every one was a picture held elsewhere
            del document['attachment']
    if not is_post and (pictures := comment_pictures(obj, base)):   # U8: its body's pictures that are ours
        named = {entry.get('url') for entry in document.get('attachment', []) if isinstance(entry, dict)}
        document['attachment'] = document.get('attachment', []) + [p for p in pictures if p['url'] not in named]
    if obj.author is not None and not obj.author.deleted:
        document['attributedTo'] = person_inline(obj.author, base)
    if is_post and (file := media_document(post, base) or copy_document(post, owner, base, document)) is not None:
        named = {entry.get('url') for entry in document.get('attachment', []) if isinstance(entry, dict)}
        if file['url'] not in named:
            document.setdefault('attachment', []).append(file)
    return activity
