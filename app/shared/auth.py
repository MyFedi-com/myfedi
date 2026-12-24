from flask_smorest import abort

import app.trusted_request as trusted_request
from app.extensions import db, cache, limiter
import app.auth.util as auth_util   # a module import: app.auth.util reaches alpha's API, which reaches this module
from app.ldap_utils import sync_user_to_ldap
from app.storefront import paid_registration
from app.models import utcnow, dummy_password_hash, verify_password_hash
from app.onion import apply_audit, is_onion_request, stamp_activity
from app.onion_account import audit_country, audit_ip, is_onion_account
from app.onion_guard import onion_login_gate, onion_login_succeeded, onion_wait_message
from app.shared.sign_up_blocks import user_email_blocked
from app.utils import ip_address, record_ip_ban, user_ip_banned, user_cookie_banned, log_login_failure


# The codes an account's second factor is tried with, by any API's password login and Lemmy's two-factor settings: one
# bucket per address, as the web's own second step ("300 per day;10 per 5 minutes", app.auth.routes.totp_login)
TOTP_LIMIT, TOTP_SCOPE = '300 per day;10 per 5 minutes', 'lemmy-totp'


# D582: the API's login. The web logs in through app.auth.util.log_user_in.
def api_log_user_in(input):
    user = log_in_with_password(input['username'], input['password'], input.get('totp_2fa_token'))
    refusal = joining_refusal(user)
    if refusal is not None:
        raise Exception(refusal)
    login_json = {'jwt': user.encode_jwt_token()}
    return login_json


def joining_refusal(user) -> str | None:
    """Why an account whose password was right gets no token yet, in Lemmy's codes (spec 2026-11-30-lemmy-v4-design
    §6), or None: its address is not checked (`email_not_verified`), or its application waits for an admin
    (`registration_application_is_pending`), as the web's login sends each to its own page instead of logging it in.
    Asked by the API logins that hand out a token, after the password, so it tells nobody else anything."""
    if not user.verified:
        return 'email_not_verified'
    if user.waiting_for_approval():
        return 'registration_application_is_pending'
    return None


def second_factor_refusal(user, code) -> str | None:
    """Why an account whose password was right is not logged in for want of its second factor, in Lemmy's codes, or
    None: an account with two-factor authentication needs a code (`missing_totp_token`) that matches
    (`incorrect_totp_token`). A code tried counts against TOTP_SCOPE's bucket, whichever API it came by; going over it
    raises the limiter's 429. A missing code is no guess, and costs nothing."""
    if not user.totp_secrets.count():
        return None
    if not isinstance(code, str) or not code.strip():
        return 'missing_totp_token'
    with limiter.shared_limit(TOTP_LIMIT, scope=TOTP_SCOPE, exempt_when=trusted_request.is_trusted_request):
        if not auth_util.totp_matched(user, code.strip()):
            return 'incorrect_totp_token'
    return None


def log_in_with_password(username: str, password: str, totp_code: str | None = None):
    """The account a username (or email, or profile URL) and password log in to, with every check and record of the
    API's login: raises Exception('incorrect_login') for any refusal, and aborts 429 while the onion gate waits. Also
    PeerTube's password grant (spec 2026-11-09-peertube-login-design §3, ruling P1) and Lemmy's login.

    Every API password login comes through here, so none can skip the second factor (owner ruling): an account with
    two-factor authentication also needs `totp_code`, or raises Exception('missing_totp_token') or
    Exception('incorrect_totp_token') (second_factor_refusal), which only follow a right password. A caller that
    passes no code logs such an account in never."""
    ip = ip_address()
    username = username.lower().strip()
    password = password.strip()

    # D584: the web login's finder, so both accept the same forms
    user = auth_util.find_user(username)
    # Onion only (spec 3.7): failed logins slow down what was typed and the account it names (OnionLoginGate)
    gate = onion_login_gate(username, user)
    if gate.wait:
        abort(429, message=str(onion_wait_message(gate.wait)))

    if not user:
        # No match for username, email or profile url was found. A wrong password's hash work, or the time taken
        # tells which names have accounts.
        verify_password_hash(dummy_password_hash(), password)
        log_login_failure()
        raise Exception('incorrect_login')

    # (onion) an account in hidden backoff is verified all the same and refused: a wrong password's answer and cost
    if not user.check_password(password, refuse=gate.hidden):
        log_login_failure()
        raise Exception('incorrect_login')

    if user.registration_pending_since is not None:   # an account that hasn't paid its first fee can't log in (M10)
        raise Exception('incorrect_login')

    if not user.is_ban_exempt() and (user.banned or user_ip_banned() or user_cookie_banned()):
        # Detect if a banned user tried to log in from a new IP address
        if user.banned and not is_onion_request() and not is_onion_account(user):
            # If so, ban their new IP address as well, or make a blocklist's row for it the ban's
            record_ip_ban(ip_address(), user.user_name + ' used new IP address')

        raise Exception('incorrect_login')

    if user.login_disabled or user_email_blocked(user):   # an admin's disable or address block: a ban's refusal
        raise Exception('incorrect_login')

    second_factor = second_factor_refusal(user, totp_code)
    if second_factor is not None:
        raise Exception(second_factor)

    onion_login_succeeded(username, user)
    stamp_activity(user)
    apply_audit(user, 'ip_address', audit_ip(user, ip))
    apply_audit(user, 'ip_address_country', audit_country(user, auth_util.get_country(ip, user=user)))
    db.session.commit()

    try:
        # the directory is no way round a domain's fee (plan S11), and has no account whose address is still to be
        # checked: it would tell which sign-ups found theirs taken (app.auth.util.create_new_user)
        if not paid_registration(user.home_domain()) and not auth_util.requires_email_verification(user):
            sync_user_to_ldap(user.user_name, user.email, password.strip())
    except Exception:
        ...

    return user

