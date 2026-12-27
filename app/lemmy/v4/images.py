"""Images in Lemmy 1.0's API: an upload (alpha's, in its bucket, named by the signed name v3's /pictrs/image serves it
by), the admin media page's list and deletion, and a health check."""
from flask import request

from app.lemmy import admin as v3_admin
from app.lemmy import arguments, pictrs
from app.lemmy.v4 import bp, paging
from app.lemmy.v4.account import media_view
from app.lemmy.v4.answers import answer, success
from app.local_only import without_local_only_actors
from app.models import File, User, user_file
from app.shared.upload import process_file_delete
from app.utils import authorise_api_user, user_access

DEFAULT_LIMIT = 20


@bp.route('/image', methods=['POST'])
def image_upload():
    """UploadImageResponse: the stored image's URL, and the signed name it is deleted by."""
    images = request.files.getlist('images[]')
    if len(images) != 1:
        raise Exception('invalid_request')
    url = pictrs.uploaded(arguments.auth(), images[0])
    return answer({'image_url': url, 'filename': pictrs.signed(url)})


@bp.route('/image/list')
def image_list():
    """PagedResponse<LocalImageView>: every upload, as the admin media page lists them ('manage media')."""
    rows, has_next = v3_admin.all_media(paging.page(), paging.limit(DEFAULT_LIMIT))
    return answer(paging.paged([media_view(*row) for row in rows], has_next))


@bp.route('/image', methods=['DELETE'])
def image_delete():
    """An upload deleted and purged from disk as the admin media page deletes one ('administer all users'); one the
    page does not list (an account hidden here) or no upload at all is not found."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    if not user_access('administer all users', user.id):
        raise Exception('not_an_admin')
    filename = arguments.fields().get('filename')
    url = pictrs.unsigned(filename) if isinstance(filename, str) else None
    owner = without_local_only_actors(User.query.join(user_file, user_file.c.user_id == User.id)
                                      .join(File, File.id == user_file.c.file_id)
                                      .filter(File.source_url == url), User).first() if url else None
    if owner is None or not process_file_delete(url, owner.id, purge=True):
        raise Exception('not_found')
    return success()


@bp.route('/image/health')
def image_health():
    """Uploads are stored by PieFed itself, which answering at all shows is up."""
    return success()
