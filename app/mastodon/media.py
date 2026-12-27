"""Media from a Mastodon app: POST /api/v2/media stores an image through the shared upload
(app.shared.upload.process_upload) and answers it processed (200); GET and PUT /api/v1/media/:id read it and set its
description, DELETE deletes it. Only the uploader reaches an upload. Images only: PieFed takes video and audio with a
post."""
import mimetypes
import os

from flask import g, jsonify, request
from sqlalchemy import text

from app.extensions import db
from app.mastodon import bp
from app.mastodon.errors import failure
from app.mastodon.statuses import attachment
from app.models import ALT_TEXT_MAX, File
from app.oauth_server.protect import require_oauth
from app.shared.upload import is_refused_upload, over_storage_quota, process_file_delete, process_upload

_PG_INT_MAX = 2 ** 31 - 1


def own_uploads(user_id: int, file_ids) -> list[File]:
    """The files among `file_ids` that `user_id` uploaded, in the order asked; an id of anyone else's is left out, and
    so is a media-library row that holds a URL someone typed (`File.wrote_its_source`): `user_file` links those to
    the person too, but no upload of theirs wrote them, and their address is whatever was typed."""
    wanted = [int(raw) for raw in file_ids if str(raw).isdigit() and 0 < int(raw) <= _PG_INT_MAX]
    if not wanted:
        return []
    owned = set(db.session.execute(text('SELECT file_id FROM "user_file" WHERE user_id = :user_id AND '
                                        'file_id IN :ids'), {'user_id': user_id, 'ids': tuple(wanted)}).scalars())
    files = {file.id: file for file in File.query.filter(File.id.in_(owned)) if file.wrote_its_source()}
    return [files[file_id] for file_id in dict.fromkeys(wanted) if file_id in files]


def _named_by_its_type(upload) -> None:
    """An upload named without an extension (PixelDroid names one by the time alone) is named by the picture type its
    part declares, which the shared upload knows its type by; Pillow still refuses what is not that picture."""
    if not os.path.splitext(upload.filename)[1] and (upload.mimetype or '').startswith('image/'):
        upload.filename += mimetypes.guess_extension(upload.mimetype) or ''


def store_upload(upload) -> File | tuple:
    """The token's person's upload stored through the shared upload, or the refusal to answer: the shared upload refuses
    a type it does not take (is_refused_upload), and nothing is taken from someone already over their storage quota, as
    the website's media library takes nothing then. Pixelfed's stories take theirs this way too."""
    if over_storage_quota(g.oauth_user.id):
        return jsonify({'error': 'Validation failed: your storage quota is used up'}), 422
    _named_by_its_type(upload)
    try:
        url = process_upload(upload, user=g.oauth_user)
    except Exception as error:
        return failure(error, refusals=(is_refused_upload,))
    return File.query.filter(File.source_url == url).order_by(File.id.desc()).first()


def description_text(value) -> str | None:
    """An image's description as stored: trimmed, cut at ALT_TEXT_MAX, and None for a blank one or for none."""
    return value.strip()[:ALT_TEXT_MAX] or None if isinstance(value, str) else None


@bp.route('/api/v2/media', methods=['POST'])
@bp.route('/api/v1/media', methods=['POST'])
@require_oauth('write:media')
def upload_media():
    """Stores an image, with its description."""
    upload = request.files.get('file')
    if upload is None or not upload.filename:
        return jsonify({'error': 'Validation failed: File is missing'}), 422
    file = store_upload(upload)
    if not isinstance(file, File):
        return file
    file.alt_text = description_text(request.form.get('description'))
    db.session.commit()
    return jsonify(attachment(file))


def _own(media_id: int) -> File | None:
    """The person's own upload `media_id`, or None."""
    found = own_uploads(g.oauth_user.id, [media_id])
    return found[0] if found else None


@bp.route('/api/v1/media/<int:media_id>')
@require_oauth('write:media')
def get_media(media_id):
    """One of the person's own uploads."""
    file = _own(media_id)
    return (jsonify(attachment(file)), 200) if file is not None else (jsonify({'error': 'Record not found'}), 404)


@bp.route('/api/v1/media/<int:media_id>', methods=['PUT'])
@require_oauth('write:media')
def update_media(media_id):
    """Sets the description of one of the person's own uploads."""
    file = _own(media_id)
    if file is None:
        return jsonify({'error': 'Record not found'}), 404
    fields = request.get_json(silent=True) if request.is_json else request.form
    if isinstance(fields, dict) and 'description' in fields:
        file.alt_text = description_text(fields.get('description'))
        db.session.commit()
    return jsonify(attachment(file))


@bp.route('/api/v1/media/<int:media_id>', methods=['DELETE'])
@require_oauth('write:media')
def delete_media(media_id):
    """The upload deleted, as the web's media library deletes one of the person's own (app.shared.upload
    .process_file_delete): whether or not a post shows it, as there."""
    file = _own(media_id)
    if file is None:
        return jsonify({'error': 'Record not found'}), 404
    process_file_delete(file.source_url, g.oauth_user.id)
    return jsonify({})
