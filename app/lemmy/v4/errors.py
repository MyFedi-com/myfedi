"""Lemmy 1.0's errors: `{"error": "<code>"}`, 401 for incorrect_login, 404 for not_found, 429 for too_many_requests,
else the status alpha's handler gives. A message that is neither one of Lemmy's codes nor one of ours (OWN) is
`unknown`, with the message beside it. Alpha's handler decides what is logged, as for v3. An endpoint not served is
404 not_found."""
from flask import jsonify
from marshmallow import ValidationError
from sqlalchemy.orm.exc import NoResultFound
from werkzeug.exceptions import HTTPException

from app.api.alpha import shared_error_handler
from app.lemmy.errors import names_nothing
from app.lemmy.v4 import bp

# lemmy-js-client 1.0's LemmyErrorType (tests/fixtures/lemmy_v4_models.json records the same list)
CODES = frozenset({'block_keyword_too_short', 'block_keyword_too_long', 'couldnt_update', 'couldnt_create',
    'report_reason_required', 'report_too_long', 'not_a_moderator', 'not_an_admin', 'cant_block_yourself',
    'cant_note_yourself', 'passwords_do_not_match', 'email_not_verified', 'email_required', 'cannot_leave_admin',
    'cannot_leave_mod', 'pictrs_response_error', 'pictrs_purge_response_error', 'pictrs_api_key_not_provided',
    'pictrs_invalid_image_upload', 'no_content_type_header', 'not_an_image_type', 'image_upload_disabled',
    'not_a_mod_or_admin', 'not_top_mod', 'not_logged_in', 'not_higher_mod', 'not_higher_admin', 'site_ban', 'deleted',
    'person_is_blocked', 'community_is_blocked', 'instance_is_blocked', 'instance_is_private', 'invalid_password',
    'invalid_invite_token', 'site_description_length_overflow', 'honeypot_failed',
    'registration_application_is_pending', 'locked', 'max_comment_depth_reached', 'no_comment_edit_allowed',
    'only_admins_can_create_communities', 'already_exists', 'language_not_allowed', 'no_post_edit_allowed',
    'nsfw_not_allowed', 'edit_private_message_not_allowed', 'application_question_required',
    'invalid_default_post_listing_type', 'registration_closed', 'registration_application_answer_required',
    'registration_username_required', 'email_already_taken', 'username_already_taken',
    'person_is_banned_from_community', 'no_id_given', 'incorrect_login', 'no_email_setup', 'local_site_not_setup',
    'invalid_email_address', 'invalid_name', 'invalid_code_verifier', 'invalid_display_name', 'invalid_matrix_id',
    'invalid_post_title', 'invalid_body_field', 'bio_length_overflow', 'alt_text_length_overflow',
    'couldnt_generate_totp', 'missing_totp_token', 'missing_totp_secret', 'missing_invite_token',
    'incorrect_totp_token', 'totp_already_enabled', 'blocked_url', 'invalid_url', 'email_send_failed', 'slurs',
    'registration_denied', 'site_name_required', 'site_name_length_overflow', 'permissive_regex', 'invalid_regex',
    'invalid_url_scheme', 'contradicting_filters', 'too_many_items', 'too_many_invites', 'ban_expiration_in_past',
    'invalid_unix_time', 'invalid_bot_action', 'tag_not_in_community', 'cant_block_local_instance', 'unknown',
    'url_length_overflow', 'oauth_authorization_invalid', 'oauth_id_claim_missing', 'oauth_username_claim_missing',
    'oauth_token_request_send_failed', 'oauth_token_request_error_status', 'oauth_token_response_parse_failed',
    'oauth_user_info_request_send_failed', 'oauth_user_info_error_status', 'oauth_user_info_parse_failed',
    'oauth_registration_closed', 'not_found', 'post_schedule_time_must_be_in_future', 'too_many_scheduled_posts',
    'cannot_combine_federation_blocklist_and_allowlist', 'couldnt_parse_pagination_token', 'plugin_error',
    'invalid_fetch_limit', 'email_notifications_disabled', 'multi_community_update_wrong_user',
    'cannot_combine_community_id_and_multi_community_id', 'multi_community_entry_limit_reached', 'too_many_requests',
    'resolve_object_failed'})
# PieFed's own refusals, which Lemmy has no code for: kept by name
OWN = frozenset({'not_supported', 'invalid_request', 'access_lapsed', 'api_disabled', 'captcha_incorrect'})
# Lemmy 0.19's codes that Lemmy 1.0 renamed
RENAMED = {'rate_limit_error': 'too_many_requests', 'site_already_exists': 'already_exists',
           'couldnt_find_object': 'resolve_object_failed', 'couldnt_find_registration_application': 'not_found',
           'token_not_found': 'not_found', 'couldnt_update_post': 'couldnt_update',
           'couldnt_update_comment': 'couldnt_update', 'couldnt_update_community': 'couldnt_update',
           'couldnt_update_user': 'couldnt_update', 'couldnt_create_post': 'couldnt_create',
           'couldnt_create_comment': 'couldnt_create', 'couldnt_create_community': 'couldnt_create',
           'insufficient_permissions': 'not_a_mod_or_admin'}
STATUS = {'incorrect_login': 401, 'not_found': 404, 'too_many_requests': 429}


def refusal(code: str, status: int | None = None, message: str | None = None):
    """Lemmy 1.0's error answer for `code`, with its status unless one is given."""
    answer = {'error': code, **({'message': message} if message else {})}
    return jsonify(answer), status or STATUS.get(code, 400)


def named(message: str) -> tuple[str, str | None]:
    """Alpha's refusal `message` as Lemmy 1.0's code, and the message to carry when it is no code of Lemmy's."""
    if names_nothing(message):
        return 'not_found', None
    name = message.strip().replace(' ', '_')
    name = RENAMED.get(name, name)
    if name in CODES or name in OWN:
        return name, None
    return 'unknown', message


def lemmy_v4_error(error):
    """The blueprint's error handler: any exception a route raises, as Lemmy 1.0's error."""
    if isinstance(error, NoResultFound) or (isinstance(error, HTTPException) and error.code == 404):
        return refusal('not_found')
    if isinstance(error, ValidationError):  # this API loads its request bodies itself, so the fault is the caller's
        return refusal('unknown', 400, str(error.messages))
    answer, status = shared_error_handler(error)
    if status == 429:
        return refusal('too_many_requests')
    if status >= 500:
        return refusal('unknown', status)
    code, message = named(answer.get_json()['message'])
    return refusal(code, STATUS.get(code, status), message)


# As v3's: Flask looks for a handler by status code before it looks by class, and the app has its own for 404 and 429
for raised in (Exception, 400, 401, 403, 404, 405, 413, 415, 422, 429):
    bp.register_error_handler(raised, lemmy_v4_error)


@bp.route('', methods=['GET', 'POST', 'PUT', 'DELETE'])
@bp.route('/<path:_anything>', methods=['GET', 'POST', 'PUT', 'DELETE'])
def not_served(_anything=''):
    """Any path of Lemmy 1.0's that has no route here: 404 not_found in Lemmy's shape."""
    return refusal('not_found')
