"""The owner's uploads through the C2S API (docs/superpowers/specs/2026-12-23-c2s-media-upload-design.md): the actor's
`uploadMedia` endpoint, its limits, an upload and reading one back, stored as the Mastodon API's uploads are
(app.mastodon.media) and published nowhere; and the owner's uploads that a post, a reply or their profile picture names.
"""
import json
import re
from io import BytesIO

from flask import current_app, g, jsonify, request
from werkzeug.datastructures import FileStorage

from app.activitypub import c2s_refusal
from app.community.forms import MAX_IMAGE_UPLOAD_BYTES
from app.extensions import db
from app.mastodon.media import own_uploads, store_upload
from app.model_helpers import guess_mime_type
from app.models import ALT_TEXT_MAX, File, User
from app.oauth_scopes import covers
from app.oauth_server.protect import insufficient_scope
from app.shared.upload import UPLOAD_IMAGE_EXTENSIONS
from app.utils import get_request, max_album_images
from app.capped_fetch import MEDIA_MAX_SECONDS

SCOPE = 'write:media'
# The picture types the shared upload takes (app.shared.upload.UPLOAD_IMAGE_EXTENSIONS), by the type a `file` part
# declares; .jpeg and .heif are other names of .jpg and .heic
MEDIA_TYPE_EXTENSIONS = {'image/gif': '.gif', 'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp',
                         'image/heic': '.heic', 'image/heif': '.heif', 'image/mpo': '.mpo', 'image/avif': '.avif',
                         'image/svg+xml': '.svg'}
SHELL_TYPES = frozenset(('Image', 'Document'))
AS_TYPES = frozenset(('application/activity+json', 'application/ld+json', 'application/json'))
PRIVATE = {'Cache-Control': 'private, no-store', 'Vary': 'Accept, Authorization'}


class Refused(c2s_refusal.Refused):
    """A request refused, nothing stored: 400 unless it says otherwise."""
    default_status = 400


def media_url(user: User) -> str:
    """The owner's `uploadMedia`."""
    return f'{user.public_url()}/media'


def upload_url(user: User, file: File) -> str:
    """An upload's id: under its uploader's `uploadMedia`."""
    return f'{media_url(user)}/{file.id}'


def limits() -> dict:
    """What an upload and a post may be, from the site's own settings."""
    return {'maxAttachments': max_album_images(), 'maxBytes': MAX_IMAGE_UPLOAD_BYTES,
            'maxDimension': current_app.config['MEDIA_IMAGE_MAX_DIMENSION'], 'maxDescription': ALT_TEXT_MAX,
            'mediaTypes': sorted(MEDIA_TYPE_EXTENSIONS)}


def image_of(user: User, file: File) -> dict:
    """An upload as its `Image`."""
    image = {'id': upload_url(user, file), 'type': 'Image', 'url': file.source_url}
    mime = guess_mime_type(file.source_url)
    if mime.startswith('image/'):
        image['mediaType'] = mime
    if file.alt_text:
        image['name'] = file.alt_text
    if file.width and file.height:
        image['width'], image['height'] = file.width, file.height
    return image


def own_upload(user: User, named) -> File | None:
    """The upload of `user`'s that `named` (an id, or an object with that `id`) names, else None."""
    url = named.get('id') if isinstance(named, dict) else named
    match = re.fullmatch(re.escape(media_url(user)) + r'/(\d{1,10})', url) if isinstance(url, str) else None
    found = own_uploads(user.id, [match.group(1)]) if match else []
    return found[0] if found else None


def description(value, what: str = 'Description') -> str | None:
    """A shell's or an attachment's `name` as alt text: trimmed text, None when blank; longer than ALT_TEXT_MAX
    refused."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) > ALT_TEXT_MAX:
        raise Refused(f'Validation failed: {what} is longer than {ALT_TEXT_MAX} characters')
    return value or None


def pictures(obj: dict, owner: User) -> list[File]:
    """The owner's uploads a post's or reply's `attachment` names, in order, each with its alt text replaced by the
    attachment's own `name` when it gives one; [] when it names none. A `Link` is a post's link, not a picture, and
    is left out. Refused: more than the site's `max_album_images`, one that is not the owner's upload, or one named
    twice."""
    raw = obj.get('attachment', [])
    items = [item for item in (raw if isinstance(raw, list) else [raw])
             if not (isinstance(item, dict) and item.get('type') == 'Link')]
    most = max_album_images()
    if len(items) > most:
        raise Refused(f'Validation failed: at most {most} pictures')
    files = []
    for item in items:
        file = own_upload(owner, item)
        if file is None:
            raise Refused('Validation failed: a picture is not yours or not there')
        if file in files:
            raise Refused('Validation failed: a picture is named twice')
        if isinstance(item, dict) and 'name' in item and (alt := description(item['name'])) is not None:
            file.alt_text = alt
        files.append(file)
    return files


def picture_bytes(file: File) -> bytes:
    """The stored upload's bytes: from this server's disk, else from its own address (media storage elsewhere)."""
    path = File.local_path_for_url(file.source_url)
    if path is not None:
        with open(path, 'rb') as stored:
            return stored.read()
    response = get_request(file.source_url, max_bytes=MAX_IMAGE_UPLOAD_BYTES, max_seconds=MEDIA_MAX_SECONDS)
    if response.status_code != 200:
        raise Refused('Validation failed: the picture could not be read', 422)
    return response.content


def as_upload(file: File) -> FileStorage:
    """The stored upload as a form's file, which the website's avatar upload takes."""
    return FileStorage(stream=BytesIO(picture_bytes(file)), filename=file.file_name or 'picture.webp',
                       content_type=guess_mime_type(file.source_url))


def _answer(document: dict, status: int = 200, location: str | None = None):
    """A document as this endpoint answers it, never cached, as it is the owner's alone."""
    response = jsonify(document)
    response.status_code = status
    response.content_type = 'application/activity+json' if 'type' in document else 'application/json'
    response.headers.update(PRIVATE)
    if location:
        response.headers['Location'] = location
    return response


def _refusal(message: str, status: int):
    """A refusal in the same private, uncached form as `_answer`."""
    response = jsonify({'error': message})
    response.status_code = status
    response.headers.update(PRIVATE)
    return response


def _shell() -> dict | None:
    """The `object` part: None when there is none; refused when it is not JSON of a picture's type."""
    part = request.files.get('object')
    raw = part.read().decode('utf-8', 'replace') if part is not None else request.form.get('object')
    if raw is None:
        return None
    try:
        shell = json.loads(raw)
    except ValueError:
        raise Refused('The object part is not JSON') from None
    if isinstance(shell, dict) and shell.get('type') == 'Create':
        shell = shell.get('object')
    if not isinstance(shell, dict) or shell.get('type') not in SHELL_TYPES or \
            (shell['type'] == 'Document' and not str(shell.get('mediaType', '')).startswith('image/')):
        raise Refused('The object part is not a picture')
    return shell


def _too_large(upload: FileStorage) -> bool:
    """Whether the upload is over the site's size limit, measured from the stream and not a declared length; the stream
    is rewound."""
    upload.stream.seek(0, 2)
    size = upload.stream.tell()
    upload.stream.seek(0)
    return size > MAX_IMAGE_UPLOAD_BYTES


def post_upload(owner: User):
    """An upload to `owner`'s `uploadMedia`: stored, answered 201. The caller's require_oauth must have checked the
    token."""
    if owner.id != g.oauth_user.id:
        return _refusal('This is not your uploadMedia', 403)
    if not covers(g.oauth_token.scope, SCOPE):
        return insufficient_scope(SCOPE)
    if request.mimetype != 'multipart/form-data':
        return _refusal('Send multipart/form-data', 415)
    upload = request.files.get('file')
    if upload is None or not upload.filename:
        return _refusal('Validation failed: File is missing', 400)
    try:
        shell = _shell()
        alt = description((shell or {}).get('name'))
    except Refused as refused:
        return _refusal(str(refused), refused.status)
    if _too_large(upload):
        return _refusal(f'Validation failed: a picture is at most {MAX_IMAGE_UPLOAD_BYTES} bytes', 413)
    extension = MEDIA_TYPE_EXTENSIONS.get(upload.mimetype)
    if extension is None or extension not in UPLOAD_IMAGE_EXTENSIONS:
        return _refusal('Validation failed: that type of picture is not taken', 422)
    upload.filename = 'upload' + extension   # the shared upload knows a picture by its name's extension
    file = store_upload(upload)
    if not isinstance(file, File):
        body, status = file
        body.headers.update(PRIVATE)
        return body, status
    file.alt_text = alt
    db.session.commit()
    return _answer(image_of(owner, file), 201, upload_url(owner, file))


def limits_answer():
    """The answer to a GET of `uploadMedia`: `limits`, to the owner the route has checked."""
    return _answer(limits())


def upload_answer(owner: User, file_id: int):
    """The answer to a GET of one upload, to the owner the route has checked: 404 for one that is not theirs, or gone.
    """
    found = own_uploads(owner.id, [file_id])
    return _answer(image_of(owner, found[0])) if found else _refusal('Record not found', 404)
