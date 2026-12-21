"""A person's account in Lemmy's API (spec 2026-11-10-lemmy-v3-design §7, W3b): signing up and out, the password, the
email check, two-factor login, deleting the account, its settings file and its uploads. Each is alpha's handler where
alpha has one, and otherwise the code the web's own page runs, with that page's rules: a password change and a
deletion also ask for the current password, which Lemmy's requests carry. No secret is logged; the only one answered
is the two-factor secret's URL, to the person setting it up, as the web's setup page shows it."""
import json

from flask import jsonify, request
from marshmallow import EXCLUDE

from app.extensions import db, limiter
from app.api.alpha.routes import is_trusted_request
from app.api.alpha.schema import UserMediaRequest, UserRegistrationRequest
from app.api.alpha.utils.user import get_user_captcha, get_user_media, post_user_logout, post_user_register
from app.api.alpha.views import user_view
from app.auth.util import confirm_email, password_reset_requested
from app.lemmy import arguments, bp, pictrs, shapes
from app.lemmy.errors import refusal
from app.lemmy.site import answer
from app.activitypub.util import lemmy_site_data
from app.federation_urls import federating_storefront
from app.models import Role, RoleGrant, User
from app.roles import RoleError, revoke_grant
import app.shared.account as shared_account
from app.user.routes import SETTINGS_IMPORT_MAX_BYTES, export_user_settings, queue_settings_import
from app.utils import authorise_api_user

REGISTER_LIMIT = '300 per day;10 per 5 minutes'   # the web form's and alpha's, a bucket of each API's own
CAPTCHA_LIMIT = '60 per hour'                      # alpha's: each one is a stored code
LOGOUT_LIMIT = '5/minute'                          # alpha's
RESET_LIMIT = '300 per day;10 per 5 minutes'       # the web's reset request


def text(fields: dict, name: str) -> str:
    value = fields.get(name)
    if not isinstance(value, str) or not value.strip():
        raise Exception('invalid_request')
    return value


# Each of Lemmy's account endpoints below is a function v3's route and v4's (app.lemmy.v4.account) both call, with one
# bucket per address shared by both versions (shared_limit: limit() would key each version's route apart)

def logged_out() -> bool:
    """The token is revoked (alpha's), in every API."""
    with limiter.shared_limit(LOGOUT_LIMIT, scope='lemmy-logout', exempt_when=is_trusted_request):
        return post_user_logout(arguments.auth())['success']


@bp.route('/api/v3/user/logout', methods=['POST'])
def logout():
    return jsonify(success=logged_out())


def registered() -> dict:
    """Alpha's registration, the web form's rules (Lemmy's names are alpha's): LoginResponse, with no token for an
    account that cannot act yet."""
    data = arguments.body(UserRegistrationRequest)
    with limiter.shared_limit(REGISTER_LIMIT, scope='lemmy-register', exempt_when=is_trusted_request):
        return post_user_register(data)


@bp.route('/api/v3/user/register', methods=['POST'])
def register():
    return jsonify(registered())


def captcha() -> dict:
    with limiter.shared_limit(CAPTCHA_LIMIT, scope='lemmy-captcha', exempt_when=is_trusted_request):
        return get_user_captcha()


@bp.route('/api/v3/user/get_captcha')
def get_captcha():
    return jsonify(captcha())


def password_changed():
    """A new password, after the current one: the account, whose new token the answer carries, since setting a
    password ends every token the account had (User.set_password). The profile form's length rule, and the directory
    is told."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    fields = arguments.fields()
    new, again, old = (text(fields, name) for name in ('new_password', 'new_password_verify', 'old_password'))
    # R1: an account with two-factor login sends its code under the login's name, `totp_2fa_token` (Lemmy's form has
    # none, so such an account changes its password on the web; app.shared.account.reauthenticate)
    shared_account.change_password(user, old, new, again, fields.get('totp_2fa_token'))
    return user


@bp.route('/api/v3/user/change_password', methods=['PUT'])
def change_password():
    return jsonify(jwt=password_changed().encode_jwt_token(), registration_created=False, verify_email_sent=False)


def reset_requested() -> None:
    """The web's reset request: a link to the address's local account, if one has it. The answer is the same whether
    or not one does, so it tells nobody which addresses have accounts."""
    email = text(arguments.fields(), 'email')
    with limiter.shared_limit(RESET_LIMIT, scope='lemmy-password-reset', exempt_when=is_trusted_request):
        password_reset_requested(email)


@bp.route('/api/v3/user/password_reset', methods=['POST'])
def password_reset():
    reset_requested()
    return jsonify(success=True)


def password_set_by_token() -> None:
    """A password set by the emailed reset link's token, as the web's reset page sets it; token_not_found for a token
    that is no longer good."""
    fields = arguments.fields()
    token, password, again = (text(fields, name) for name in ('token', 'password', 'password_verify'))
    user = User.verify_reset_password_token(token)
    if user is None:
        raise Exception('token_not_found')   # Lemmy's code, not the not_found an unknown object answers
    if password != again:
        raise Exception('passwords_do_not_match')
    user.set_password(password)
    db.session.commit()


@bp.route('/api/v3/user/password_change', methods=['POST'])
def password_change():
    try:
        password_set_by_token()
    except Exception as refused:
        if str(refused) == 'token_not_found':   # v3's own code, which alpha's handler would read as not found
            return refusal('token_not_found')
        raise
    return jsonify(success=True)


def email_checked() -> None:
    """The emailed link's check, by its token: an account that has not paid has been sent no link (plan S13), and a
    banned one is refused, as on the web; token_not_found for a token nobody holds."""
    token = text(arguments.fields(), 'token')
    user = User.query.filter_by(verification_token=token, registration_pending_since=None).first()
    if user is None:
        raise Exception('token_not_found')
    if user.banned:
        raise Exception('site_ban')
    if not user.verified:
        confirm_email(user)


@bp.route('/api/v3/user/verify_email', methods=['POST'])
def verify_email():
    try:
        email_checked()
    except Exception as refused:
        if str(refused) == 'token_not_found':
            return refusal('token_not_found')
        raise
    return jsonify(success=True)


def account_deleted() -> None:
    """The account deleted as its settings page deletes it, after the password. PieFed's deletion takes the account's
    content as the web's does, whatever `delete_content` says; the first account is never deleted."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    fields = arguments.fields()   # R1: the code, on an account with two-factor login, under the login's name
    shared_account.delete_account(user, text(fields, 'password'), fields.get('totp_2fa_token'))


@bp.route('/api/v3/user/delete_account', methods=['POST'])
def delete_account():
    account_deleted()
    return jsonify(success=True)


def settings_file() -> dict:
    """The settings file the web's export writes, which is Lemmy's format."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    return json.loads(export_user_settings(user).getvalue())


@bp.route('/api/v3/user/export_settings')
def export_settings():
    return jsonify(settings_file())


def settings_imported(fields=None) -> None:
    """A settings file (Lemmy's format, which the web's export also writes; the request's body unless given) imported
    in the background, as the web's import does, at most the size the web takes."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    if fields is None:   # as given, nulls and all: it is a file to store, not a request to load
        fields = request.get_json(silent=True)
    imported = json.dumps(fields).encode()
    if not isinstance(fields, dict) or not fields or len(imported) > SETTINGS_IMPORT_MAX_BYTES:
        raise Exception('invalid_request')
    queue_settings_import(user, imported)


@bp.route('/api/v3/user/import_settings', methods=['POST'])
def import_settings():
    settings_imported()
    return jsonify(success=True)


@bp.route('/api/v3/user/leave_admin', methods=['POST'])
def leave_admin():
    """An admin gives up the Admin role. PieFed's rule (RB2) is that another admin takes it away, never its holder,
    so this is refused unless the account is the first, which may."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    grant = RoleGrant.query.join(Role, Role.id == RoleGrant.role_id).filter(RoleGrant.user_id == user.id,
                                                                           Role.built_in.is_(True)).first()
    if grant is None:
        raise Exception('not_an_admin')
    try:
        revoke_grant(user, grant)
    except RoleError:
        raise Exception('cannot_leave_admin')
    return answer(lemmy_site_data(federating_storefront()))


@bp.route('/api/v3/user/list_logins')
def list_logins():
    """PieFed keeps no list of the tokens it has issued (each is checked by its signature), so there is none to show."""
    authorise_api_user(arguments.auth())
    return jsonify([])


def totp_generated() -> str:
    """Refused (R1): two-factor login is changed only by a request that carries the current password, and Lemmy's
    generate and update carry none, so an app's token alone would do it. The web's settings page sets it up."""
    authorise_api_user(arguments.auth())
    raise Exception('couldnt_generate_totp')


@bp.route('/api/v3/user/totp/generate', methods=['POST'])
def generate_totp():
    return jsonify(totp_secret_url=totp_generated())


@bp.route('/api/v3/user/totp/update', methods=['POST'])
def update_totp():
    return jsonify(enabled=totp_updated())


def totp_updated() -> bool:
    """Refused (R1), as totp_generated: Lemmy's update carries a code but never the password."""
    authorise_api_user(arguments.auth())
    raise Exception('couldnt_update_user')


def media_view(url: str, person: dict, owner_id: int) -> dict:
    """LocalImageView of an upload: its alias is the signed name /pictrs/image serves it by (app.lemmy.pictrs). PieFed
    keeps no date for an upload."""
    token = pictrs.signed(url)
    return {'local_image': {'local_user_id': owner_id, 'pictrs_alias': token, 'pictrs_delete_token': token,
                            'published': shapes.EPOCH}, 'person': shapes.person(person)}


def own_media(query: dict) -> tuple[list, str | None]:
    """The person's own uploads (alpha's media list) for `query` (`page`, `limit`), as (url, alpha's Person, owner id)
    each, and alpha's next page."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    data = UserMediaRequest().load(query, unknown=EXCLUDE)
    person = user_view(user=user, variant=1)
    alpha = get_user_media(arguments.auth(), data)
    return [(row['url'], person, user.id) for row in alpha['media']], alpha['next_page']


@bp.route('/api/v3/account/list_media')
def list_media():
    return jsonify(images=[media_view(*row) for row in own_media(arguments.query(('page', 'limit')))[0]])


@bp.route('/api/v3/user/donation_dialog_shown', methods=['POST'])
def donation_dialog_shown():
    """PieFed shows no Lemmy donation dialog, so there is nothing to mark: the dialog only hides (spec §3)."""
    authorise_api_user(arguments.auth())
    return jsonify(success=True)
