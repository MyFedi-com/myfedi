"""A person's account in Lemmy 1.0's API: logging in and out, signing up, the password, the emailed check, two-factor
login, settings, blocks, uploads, avatar and banner, and the unread counts. Most run v3's functions, alpha's handlers
or the web page's code, with their checks. What PieFed keeps none of (a list of logins, invites) is empty or refused."""
from flask import request

from app.extensions import limiter
from app.trusted_request import is_trusted_request
from app.api.alpha.schema import BlockCommunityRequest, BlockInstanceRequest, UserBlockRequest, \
    UserSaveSettingsRequest
from app.api.alpha.utils.community import post_community_block
from app.api.alpha.utils.site import post_site_block
from app.api.alpha.utils.upload import post_upload_user_image
from app.api.alpha.utils.user import post_user_block, put_user_save_user_settings
from app.api.alpha.views import user_view
from app.auth.util import verification_resent
from app.lemmy import account as v3_account, arguments, pictrs
from app.lemmy.admin import pending_application_count
from app.lemmy.moderation import report_counts
from app.lemmy.settings import settings_saved
from app.lemmy.site import logged_in
from app.lemmy.v4 import bp, names, paging, shapes
from app.lemmy.v4.answers import answer, success
from app.lemmy.v4.inbox import unread_notification_count
from app.lemmy.v4.multi import followed_feeds
from app.shared.upload import process_file_delete
from app.utils import authorise_api_user

RESEND_LIMIT = '300 per day;10 per 5 minutes'
SETTINGS = ('show_nsfw', 'show_read_posts', 'display_name', 'bio', 'matrix_user_id', 'bot_account',
            'send_notifications_to_email', 'show_bot_accounts', 'blur_nsfw')
# Controversial is no default PieFed has, so it takes the nearest
DEFAULT_COMMENT_SORTS = {'hot': 'Hot', 'top': 'Top', 'new': 'New', 'old': 'Old', 'controversial': 'Hot'}


def _login_response(user=None, registration_created: bool = False, verify_email_sent: bool = False):
    """LoginResponse: a new token for the account given, none without one."""
    return answer({'jwt': user.encode_jwt_token() if user is not None else None,
                   'registration_created': registration_created, 'verify_email_sent': verify_email_sent})


@bp.route('/account/auth/login', methods=['POST'])
def login():
    """Lemmy 1.0's password login (v3's)."""
    return _login_response(logged_in())


@bp.route('/account/auth/logout', methods=['POST'])
def logout():
    """Revokes the request's token."""
    return answer({'success': v3_account.logged_out()})


@bp.route('/account/auth/register', methods=['POST'])
def register():
    """LoginResponse, with no token for an account that cannot act yet (alpha's)."""
    return answer(v3_account.registered())


@bp.route('/account/auth/get_captcha')
def get_captcha():
    """The sign-up form's captcha."""
    return answer(v3_account.captcha())


@bp.route('/account/auth/password_reset', methods=['POST'])
def password_reset():
    """Asks for a reset link by email; the answer never says whether the address has an account."""
    v3_account.reset_requested()
    return success()


@bp.route('/account/auth/password_change', methods=['POST'])
def password_change():
    """Sets a password by the emailed reset link's token."""
    v3_account.password_set_by_token()
    return success()


@bp.route('/account/auth/verify_email', methods=['POST'])
def verify_email():
    """Confirms an email address by the emailed link's token."""
    v3_account.email_checked()
    return success()


@bp.route('/account/auth/resend_verification_email', methods=['POST'])
def resend_verification_email():
    """The web's resend page: the check sent again to the local account with the address, if one has it; the same
    answer either way. A send that fails is Lemmy's email_send_failed."""
    email = v3_account.text(arguments.fields(), 'email')
    with limiter.shared_limit(RESEND_LIMIT, scope='lemmy-resend-verification', exempt_when=is_trusted_request):
        try:
            verification_resent(email)
        except Exception:
            raise Exception('email_send_failed')
    return success()


@bp.route('/account/auth/change_password', methods=['PUT'])
def change_password():
    """Changes the password, answered with the token that replaces the ended ones."""
    return _login_response(v3_account.password_changed())


@bp.route('/account/auth/totp/generate', methods=['POST'])
def generate_totp():
    """Always refused, as v3's (totp_generated)."""
    return answer({'totp_secret_url': v3_account.totp_generated()})


@bp.route('/account/auth/totp/edit', methods=['POST'])
def edit_totp():
    """Always refused, as v3's (totp_updated)."""
    return answer({'enabled': v3_account.totp_updated()})


@bp.route('/account')
def my_user():
    """MyUserInfo: the person's own account, settings, follows, moderated communities, blocks and followed feeds."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    return answer(shapes.my_user(user_view(user=user, variant=6), user, followed_feeds(user)))


@bp.route('/account', methods=['DELETE'])
def delete_account():
    """Deletes the person's own account, after the password."""
    v3_account.account_deleted()
    return success()


@bp.route('/account/validate_auth')
def validate_auth():
    """Whether the request's token is still good."""
    authorise_api_user(arguments.auth())
    return success()


@bp.route('/account/login/list')
def list_logins():
    """Always empty: PieFed keeps no list of the tokens it issues."""
    authorise_api_user(arguments.auth())
    return answer({'logins': []})


@bp.route('/account/donation_dialog_shown', methods=['POST'])
def donation_dialog_shown():
    """Nothing to mark: PieFed shows no Lemmy donation dialog."""
    authorise_api_user(arguments.auth())
    return success()


BACKUP_LISTS = ('followed_communities', 'saved_posts', 'saved_comments', 'blocked_communities', 'blocked_users')


@bp.route('/account/settings/export')
def export_settings():
    """The web's settings file in Lemmy 1.0's UserSettingsBackup: a blocked instance in both instance lists, the
    person's settings as LocalUser."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    exported = v3_account.settings_file()
    blocked = exported.get('blocked_instances') or []
    return answer({'display_name': exported.get('display_name'), 'bio': exported.get('bio'),
                   'avatar': exported.get('avatar'), 'banner': exported.get('banner'),
                   'matrix_id': exported.get('matrix_id'), 'bot_account': bool(exported.get('bot_account')),
                   'settings': shapes.local_user(user),
                   **{name: exported.get(name) or [] for name in BACKUP_LISTS},
                   'blocked_instances_communities': blocked, 'blocked_instances_persons': blocked,
                   'blocking_keywords': [], 'discussion_languages': []})


@bp.route('/account/settings/import', methods=['POST'])
def import_settings():
    """A settings file imported as v3 imports one, Lemmy 1.0's two instance lists read as the web's one."""
    given = request.get_json(silent=True)
    if isinstance(given, dict):
        both = [domain for name in ('blocked_instances_communities', 'blocked_instances_persons')
                for domain in (given.pop(name, None) or []) if isinstance(domain, str)]
        if both:
            given['blocked_instances'] = sorted(set(both) | set(given.get('blocked_instances') or []))
    v3_account.settings_imported(given)
    return success()


@bp.route('/account/settings/save', methods=['PUT'])
def save_settings():
    """Lemmy 1.0's settings under 0.19's names, saved as v3 saves them; what PieFed has no such thing for is not
    kept."""
    fields = arguments.fields()
    given = {name: fields[name] for name in SETTINGS if name in fields}
    if 'default_post_sort_type' in fields:
        given['default_sort_type'] = names.chosen(names.POST_SORTS, fields['default_post_sort_type'])
    if 'default_listing_type' in fields:
        given['default_listing_type'] = names.chosen(names.LISTINGS, fields['default_listing_type'])
    settings_saved(given, names.chosen(DEFAULT_COMMENT_SORTS, fields.get('default_comment_sort_type')))
    return success()


@bp.route('/account/unread_counts')
def unread_counts():
    """UnreadCountsResponse: the notifications, and for whoever deals with them the reports and applications."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    reports = sum(report_counts(user, None))
    return answer({'notification_count': unread_notification_count(user), 'report_count': reports,
                   'pending_follow_count': 0, 'registration_application_count': pending_application_count(user)})


@bp.route('/account/block/person', methods=['POST'])
def block_person():
    """Blocks a person, or unblocks them."""
    data = arguments.body(UserBlockRequest)
    return answer({'person_view': shapes.person_view(post_user_block(arguments.auth(), data)['person_view'])})


@bp.route('/account/block/community', methods=['POST'])
def block_community():
    """Blocks a community, or unblocks it."""
    alpha = post_community_block(arguments.auth(), arguments.body(BlockCommunityRequest))
    return answer({'community_view': shapes.community_view(alpha['community_view']), 'discussion_languages': []})


@bp.route('/account/block/instance/communities', methods=['POST'])
@bp.route('/account/block/instance/persons', methods=['POST'])
def block_own_instance():
    """PieFed's instance block, which blocks the instance's communities and persons both: MyUserInfo
    lists the instance in both lists."""
    post_site_block(arguments.auth(), arguments.body(BlockInstanceRequest))
    return success()


@bp.route('/account/media/list')
def list_own_media():
    """The person's own uploads (v3's, alpha's media list), each named by its signed name."""
    rows, alpha_next = v3_account.own_media(paging.arguments())
    return answer(paging.paged([media_view(*row) for row in rows], alpha_next is not None))


def media_view(url: str, person: dict, owner_id: int) -> dict:
    """LocalImageView of an upload: its alias is the signed name it is deleted by (app.lemmy.pictrs). PieFed keeps no
    date for an upload."""
    return {'local_image': {'pictrs_alias': pictrs.signed(url), 'published_at': shapes.EPOCH, 'person_id': owner_id},
            'person': shapes.person(person)}


def _upload_url() -> str:
    """The stored image a request's `filename` names (a signed name), or not_found."""
    filename = arguments.fields().get('filename') or request.args.get('filename') or ''
    url = pictrs.unsigned(filename) if isinstance(filename, str) else None
    if url is None:
        raise Exception('not_found')
    return url


@bp.route('/account/media', methods=['DELETE'])
def delete_own_media():
    """One of the person's own uploads deleted, as their media page deletes one; another's is not found."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    if not process_file_delete(_upload_url(), user.id):
        raise Exception('not_found')
    return success()


def _image(saved_as: str):
    """The person's avatar or cover set to an image uploaded with the request (`images[]`), as their settings page
    sets one: UploadImageResponse."""
    images = request.files.getlist('images[]')
    if len(images) != 1:
        raise Exception('invalid_request')
    url = pictrs.uploaded(arguments.auth(), images[0])
    put_user_save_user_settings(arguments.auth(), UserSaveSettingsRequest().load({saved_as: url}))
    return answer({'image_url': url, 'filename': pictrs.signed(url)})


def _no_image(saved_as: str):
    """The person's avatar or cover removed (alpha's: a null removes it), as their settings page removes one."""
    put_user_save_user_settings(arguments.auth(), UserSaveSettingsRequest().load({saved_as: None}))
    return success()


@bp.route('/account/avatar', methods=['POST'])
def upload_own_avatar():
    """Sets the person's avatar."""
    return _image('avatar')


@bp.route('/account/avatar', methods=['DELETE'])
def delete_own_avatar():
    """Removes the person's avatar."""
    return _no_image('avatar')


@bp.route('/account/banner', methods=['POST'])
def upload_own_banner():
    """Sets the person's banner, PieFed's cover."""
    return _image('cover')


@bp.route('/account/banner', methods=['DELETE'])
def delete_own_banner():
    """Removes the person's banner."""
    return _no_image('cover')


@bp.route('/account/invite', methods=['POST', 'DELETE'])
def own_invite():
    """Not supported: PieFed's invitations are to a community, not to the site."""
    authorise_api_user(arguments.auth())
    raise Exception('not_supported')


@bp.route('/account/invite/list')
def list_invites():
    """Always empty, as own_invite says."""
    authorise_api_user(arguments.auth())
    paging.arguments()
    return answer(paging.paged([], False))
