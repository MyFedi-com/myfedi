"""Signing up, the emailed check and a password reset from PeerTube's app. Each runs the code of the web's own pages and
has a rate limit, and is open on a private domain, as those pages are (app.login_gate).

PeerTube's register issues no token; the answer is only the account's state. The resend and reset answer 204 whether or
not the address has an account, so they tell nobody which addresses do.
"""
import hmac

from flask import g, jsonify, request

from app.extensions import db, limiter
from app.trusted_request import is_trusted_request
from app.auth.util import confirm_email, password_reset_requested, register_user_from_api, verification_resent
from app.local_only import hidden_here
from app.models import User, UserRegistration
from app.onion import is_onion_request
from app.peertube import bp
from app.peertube.entities import problem
from app.referral import referral_mode_on
from app.storefront import current_storefront, signup_open_to
from app.utils import captcha_enabled, get_setting

REGISTER_LIMIT = '300 per day;10 per 5 minutes'   # the web form's
RESEND_LIMIT = '300 per day;10 per 5 minutes'   # the web's resend page's
RESET_LIMIT = '300 per day;10 per 5 minutes'   # the web's reset request's
VERIFY_LIMIT = '100 per day;10 per 5 minutes'   # a guess at an emailed check is a guess at a secret
CLOSED = ('registration_closed', 'registration_declined')
PENDING, ACCEPTED = {'id': 1, 'label': 'Pending'}, {'id': 3, 'label': 'Accepted'}
MAX_FIELD = 2000


def signup_open() -> bool:
    """Whether an app may offer sign-up here: open or by application (with its question set), on a clearnet domain whose
    sign-up is open, with no captcha, which an app cannot answer. A referral code is the web form's to take."""
    mode = g.site.registration_mode
    return (mode in ('Open', 'RequireApplication') and not current_storefront().is_onion and not is_onion_request()
            and signup_open_to(current_storefront(), referral_mode_on(g.site)) and not captcha_enabled()
            and (mode == 'Open' or bool(g.site.application_question)))


def signup_config() -> dict:
    """/api/v1/config's `signup`."""
    allowed = signup_open()
    return {'allowed': allowed, 'allowedForCurrentIP': allowed,
            'requiresApproval': g.site.registration_mode == 'RequireApplication',
            'requiresEmailVerification': bool(get_setting('email_verification', True)), 'minimumAge': 16}


def _fields() -> dict:
    """The request's JSON object, or its form when it sent none."""
    fields = request.get_json(silent=True)
    return fields if isinstance(fields, dict) else request.form.to_dict()


def _text(fields: dict, name: str) -> str:
    """A field's text cut to MAX_FIELD, or '' when it is not text."""
    value = fields.get(name)
    return value[:MAX_FIELD] if isinstance(value, str) else ''


def _register(reason: str | None):
    """Sign up through the web form's code and rate limit, with `reason` as the application's answer. Answers whether
    the account waits for approval."""
    fields = _fields()
    data = {'username': _text(fields, 'username'), 'email': _text(fields, 'email'),
            'password': _text(fields, 'password'), 'password_verify': _text(fields, 'password'),
            'answer': reason or ''}
    with limiter.limit(REGISTER_LIMIT, scope='peertube-register', exempt_when=is_trusted_request):
        try:
            user, _answer, _usable = register_user_from_api(data)
        except Exception as refused:   # each of the web form's refusals is a bare Exception carrying its reason
            db.session.rollback()
            if str(refused) in CLOSED:
                return problem(403, 'forbidden', 'User registration is not enabled')
            return problem(400, 'invalid_request', str(refused) or 'Invalid request')
    waiting = UserRegistration.query.filter_by(user_id=user.id).first() is not None
    return jsonify({'state': PENDING if waiting else ACCEPTED})


@bp.route('/api/v1/users/register', methods=['POST'])
def register():
    """An account at once, where sign-up needs no application (PeerTube's register refuses where one is needed)."""
    if g.site.registration_mode == 'RequireApplication':
        return problem(403, 'forbidden', 'Signup requires approval: send a registration request')
    return _register(None)


@bp.route('/api/v1/users/registrations/request', methods=['POST'])
def request_registration():
    """An application with its reason, which the admins review as they review the web form's."""
    if g.site.registration_mode != 'RequireApplication':
        return problem(400, 'invalid_request', 'Signup approval is not enabled on this instance')
    reason = _text(_fields(), 'registrationReason').strip()
    if not reason:
        return problem(400, 'invalid_request', 'registrationReason is required')
    return _register(reason)


@bp.route('/api/v1/users/ask-send-verify-email', methods=['POST'])
@bp.route('/api/v1/users/registrations/ask-send-verify-email', methods=['POST'])
def ask_send_verify_email():
    """Send the emailed check again, to an account or an applicant."""
    email = _text(_fields(), 'email').strip()
    if not email:
        return problem(400, 'invalid_request', 'email is required')
    with limiter.limit(RESEND_LIMIT, scope='peertube-resend', exempt_when=is_trusted_request):
        try:
            verification_resent(email)
        except Exception:
            db.session.rollback()
            return problem(503, 'service_unavailable', 'The email could not be sent')
    return '', 204


def _check(user: User | None):
    """The emailed check's token for `user`, compared in constant time: one nobody holds, a banned account's and an
    unpaid sign-up's (sent no link) are refused alike."""
    token = _text(_fields(), 'verificationString')
    with limiter.limit(VERIFY_LIMIT, scope='peertube-verify', exempt_when=is_trusted_request):
        if user is None or user.ap_id is not None or user.deleted or user.banned or not token or hidden_here(user, True) \
                or user.registration_pending_since is not None or not user.verification_token \
                or not hmac.compare_digest(user.verification_token.encode(), token.encode()):
            return problem(403, 'forbidden', 'Invalid verification string')
    if not user.verified:
        confirm_email(user)
    return '', 204


@bp.route('/api/v1/users/<int:user_id>/verify-email', methods=['POST'])
def verify_user_email(user_id):
    """Confirm an account's address."""
    return _check(db.session.get(User, user_id))


@bp.route('/api/v1/users/registrations/<int:registration_id>/verify-email', methods=['POST'])
def verify_registration_email(registration_id):
    """Confirm an applicant's address."""
    application = db.session.get(UserRegistration, registration_id)
    return _check(db.session.get(User, application.user_id) if application is not None else None)


@bp.route('/api/v1/users/ask-reset-password', methods=['POST'])
def ask_reset_password():
    """Send a password reset link."""
    email = _text(_fields(), 'email').strip()
    if not email:
        return problem(400, 'invalid_request', 'email is required')
    with limiter.limit(RESET_LIMIT, scope='peertube-reset', exempt_when=is_trusted_request):
        try:
            password_reset_requested(email)
        except Exception:
            db.session.rollback()
            return problem(503, 'service_unavailable', 'The email could not be sent')
    return '', 204
