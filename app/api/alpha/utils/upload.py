from app.models import User
from flask_login import current_user

from app.shared.upload import over_storage_quota, process_upload, process_file_delete
from app.storefront import acting_domain, storefront_link
from app.utils import ApiAuthError, authorise_api_user


QUOTA_REFUSED = 'Validation failed: your storage quota is used up'


def post_upload_image(auth, image_file=None):
    # D880: a presented token must authorise by itself; only a request with no
    # token at all falls back to the browser session.
    if auth:
        user: User = authorise_api_user(auth, return_type="model")
    elif current_user.is_authenticated:
        user = current_user
    else:
        raise ApiAuthError('incorrect_login')

    # The storage quota, as the website's media library and the C2S and Mastodon APIs hold it (the Owner,
    # 2026-12-23, in place of D881/D1061's none): this is also where the website's editor, Lemmy's pictrs and
    # PeerTube's channel images upload
    if over_storage_quota(user.id):
        raise Exception(QUOTA_REFUSED)
    url = process_upload(image_file, user=user)
    # stored canonical; the editor that asked shows it, so it names the storefront it was asked on. The URL it then
    # writes into Markdown is canonicalised when that is saved
    return {'url': storefront_link(url)}


def post_upload_community_image(auth, image_file=None):
    user: User = authorise_api_user(auth, return_type="model")
    if over_storage_quota(user.id):   # as post_upload_image holds it (a security review, 2026-12-23)
        raise Exception(QUOTA_REFUSED)
    # counted against the uploader, in their media library, as their other uploads are (the Owner, 2026-12-24), and
    # still stored on the domain acting, which the community or account it is for may not be yet
    url = process_upload(image_file, destination='communities', user=user, owner=acting_domain())
    return {'url': storefront_link(url)}


def post_upload_user_image(auth, image_file=None):
    user: User = authorise_api_user(auth, return_type="model")
    if over_storage_quota(user.id):   # as post_upload_image holds it (a security review, 2026-12-23)
        raise Exception(QUOTA_REFUSED)
    url = process_upload(image_file, destination='users', user=user, owner=acting_domain())   # as the community's
    return {'url': storefront_link(url)}


def post_image_delete(auth, data):
    if auth:
        user_id = authorise_api_user(auth)
    elif current_user.is_authenticated:
        user_id = current_user.id
    else:
        raise ApiAuthError('incorrect_login')
    process_file_delete(data['file'], user_id=user_id)
    return {'result': 'ok'}
