"""A person's own account through an app: a new password, the account deleted, two-factor login turned on and off.

Every API asks the same of every app: a token alone is never enough. The request carries the current password (counted
in one bucket per address whichever API asks) and, on an account with two-factor login, a current code from its secret
(in the login's shared bucket of codes, app.shared.auth.TOTP_SCOPE): `reauthenticate`. Turning two-factor on asks the
password when the secret is made and a code from it to switch it on. The first account is never deleted; a new password
ends every token. Stricter than the web's settings page, which asks no current password for a new one.
"""
import pyotp

from app.extensions import db, limiter
import app.api.alpha.routes as alpha_routes   # a module import: the web's user pages reach this module first
from app.branding import current_branding
from app.ldap_utils import sync_user_to_ldap
from app.log_scrub import log_ldap_sync_failure
from app.models import User, UserTotpSecret
from app.onion_store import onion_store_needed, request_redis
import app.shared.auth as shared_auth   # a module import: the web's user pages reach this module mid-import of it
import app.user.routes as user_routes   # a module import, as above

PASSWORD_LIMIT = '20/hour'           # a current password is checked: the login's
PASSWORD_SCOPE = 'lemmy-change-password'
DELETE_SCOPE = 'lemmy-delete-account'
TOTP_PENDING_SECONDS = 600           # a secret generated waits this long for its first code
PASSWORD_LENGTH = (8, 129)           # the profile form's new password (app.user.forms.ProfileForm)


def _password_checked(user: User, password, scope: str) -> None:
    """Raise Exception('incorrect_login') unless `password` is the account's; every try counts against the bucket
    `scope`."""
    with limiter.shared_limit(PASSWORD_LIMIT, scope=scope, exempt_when=alpha_routes.is_trusted_request):
        if not isinstance(password, str) or not user.check_password(password):
            raise Exception('incorrect_login')


def reauthenticate(user: User, password, code, scope: str = PASSWORD_SCOPE) -> None:
    """The one rule for a change of the account's security: the current password, then, on an account with two-factor
    login, a current code from its secret (the login's order: a code is tried only after a right password, so a wrong
    one tells nothing of the code). Raises Exception('incorrect_login'), ('missing_totp_token') or
    ('incorrect_totp_token'); going over a bucket raises the limiter's 429."""
    _password_checked(user, password, scope)
    refusal = shared_auth.second_factor_refusal(user, code)
    if refusal is not None:
        raise Exception(refusal)


def change_password(user: User, current, new, again=None, code=None) -> None:
    """A new password, after the current one and the second factor's code (reauthenticate), with the profile form's
    length rule; `again` must match when given. Setting a password ends every token the account had
    (User.set_password), and the directory is told. Raises what reauthenticate raises, or
    Exception('passwords_do_not_match') or ('invalid_password')."""
    reauthenticate(user, current, code)
    if not isinstance(new, str) or (again is not None and new != again):
        raise Exception('passwords_do_not_match' if isinstance(new, str) else 'invalid_password')
    if not PASSWORD_LENGTH[0] <= len(new.strip()) <= PASSWORD_LENGTH[1]:
        raise Exception('invalid_password')
    user.set_password(new)
    db.session.commit()
    try:
        sync_user_to_ldap(user.user_name, user.email, new.strip())
    except Exception as failure:   # as the profile page: a directory that fails does not undo the change
        log_ldap_sync_failure(user.user_name, failure)


def delete_account(user: User, password, code=None) -> None:
    """The account deleted as its settings page deletes it (delete_own_account), after its password and the second
    factor's code (reauthenticate); never the first account. Raises what reauthenticate raises, or
    Exception('couldnt_update_user')."""
    reauthenticate(user, password, code, DELETE_SCOPE)
    if user.id == 1:
        raise Exception('couldnt_update_user')
    user_routes.delete_own_account(user)


def _pending_key(user: User) -> str:
    """Where a two-factor secret waits for its first code."""
    return f'lemmy-totp-pending:{user.id}'


def totp_begin(user: User, password) -> tuple[str, str]:
    """A new two-factor secret, after the current password, as the web's setup page makes one, kept (in the onion store
    over the onion) until a code from it turns it on: (the secret, its URL). Raises Exception('incorrect_login') or
    ('totp_already_enabled')."""
    _password_checked(user, password, PASSWORD_SCOPE)
    if user.totp_secrets.count():
        raise Exception('totp_already_enabled')
    secret = pyotp.random_base32()
    with onion_store_needed():
        request_redis().set(_pending_key(user), secret, ex=TOTP_PENDING_SECONDS)
    return secret, pyotp.TOTP(secret).provisioning_uri(name=user.email or user.user_name,
                                                       issuer_name=current_branding().name)


def totp_pending(user: User) -> str | None:
    """The secret made for `user` that waits for its first code, or None once it has expired or been used."""
    with onion_store_needed():
        pending = request_redis().get(_pending_key(user))
    return pending.decode() if isinstance(pending, bytes) else pending


def totp_enable(user: User, code) -> None:
    """Two-factor login on, by a code from the secret just generated; the code counts in every login's bucket.
    Raises Exception('missing_totp_secret') or ('incorrect_totp_token')."""
    with limiter.shared_limit(shared_auth.TOTP_LIMIT, scope=shared_auth.TOTP_SCOPE,
                              exempt_when=alpha_routes.is_trusted_request):
        secret = totp_pending(user)
        if secret is None:
            raise Exception('missing_totp_secret')
        if not isinstance(code, str) or not pyotp.TOTP(secret).verify(code.strip(), valid_window=1):
            raise Exception('incorrect_totp_token')
        totp_secret = UserTotpSecret(user_id=user.id)
        totp_secret.set_secret(secret)
        db.session.add(totp_secret)
        db.session.commit()
        with onion_store_needed():
            request_redis().delete(_pending_key(user))


def _totp_removed(user: User) -> None:
    """Delete every two-factor secret of the account; the caller has reauthenticated the person."""
    UserTotpSecret.query.filter_by(user_id=user.id).delete()
    db.session.commit()


def totp_secret_removed(user: User, secret: UserTotpSecret, password, code) -> None:
    """One of the person's own two-factor secrets removed, after the current password and a current code
    (reauthenticate): the web's Security page. Raises what reauthenticate raises."""
    reauthenticate(user, password, code)
    db.session.delete(secret)
    db.session.commit()


def totp_disable(user: User, password, code) -> None:
    """Two-factor login off, by the current password and a code from the person's own secret (reauthenticate), so a
    stolen password alone does not take the second factor away. Raises Exception('missing_totp_secret') when it is not
    on, or what reauthenticate raises."""
    if not user.totp_secrets.count():
        raise Exception('missing_totp_secret')
    reauthenticate(user, password, code)
    _totp_removed(user)
