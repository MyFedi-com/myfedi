"""OAuth 2 apps, codes and tokens. A secret is random and shown once, except the PeerTube local client's, which is made
from the site's key and given to anyone who asks. Each is kept as a SHA-256 digest, so a copy of the database holds no
usable credential; a raw value is found by its digest. A code or token belongs to the domain (storefront) it was issued
on: presented on another domain it is not found, so it cannot be used, exchanged, refreshed or revoked there.
"""
import hmac
import secrets
from datetime import timedelta
from hashlib import sha256

from flask import current_app
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import PEERTUBE_LOCAL_CLIENT_PREFIX, OAuthApp, OAuthCode, OAuthToken, User, UserRegistration, utcnow
from app.tables.email_blocks import user_email_refused
from app.oauth_scopes import GPODDER_SCOPE
from app.storefront import current_storefront

CODE_LIFETIME_SECONDS = 600
LOCAL_CLIENT_SCOPE = 'read write follow'   # what PeerTube's apps do: read, comment, rate and subscribe


def here() -> str:
    """The domain this request came in on: the one a code or token is issued on, and found on."""
    return current_storefront().domain


def digest(value: str) -> str:
    """How a secret is stored and looked up. Unsalted is enough, as every secret here is random or derived from the
    site's key.
    """
    return sha256(value.encode()).hexdigest()


def new_secret() -> str:
    """A fresh random secret for a client, a code or a token."""
    return secrets.token_urlsafe(32)


def usable_user(user: User | None) -> bool:
    """Whether a token may act for `user`: the checks the alpha API makes of its own tokens (authorise_api_user), and
    the web login's refusals of an account that has not finished joining: a paid domain's sign-up not yet paid for
    (`registration_pending_since`), and an application not yet approved (waiting for its address check, -1, or for
    an admin, 0). However a token was made, it acts for nobody who could not log in on the web."""
    return user is not None and user.ap_id is None and user.verified and not user.banned and not user.deleted \
        and not user.login_disabled and not user_email_refused(user) \
        and user.registration_pending_since is None and not user.access_has_lapsed() \
        and db.session.query(UserRegistration.id).filter(UserRegistration.user_id == user.id,
                                                         UserRegistration.status <= 0).first() is None


def usable_token(token: OAuthToken) -> bool:
    """Whether `token` still acts for its person: one who can sign in, and has not changed password since it was
    made. An app's own token has nobody to check."""
    if token.user_id is None:
        return True
    user = db.session.get(User, token.user_id)
    if not usable_user(user):
        return False
    return not (user.password_updated_at and token.created_at < user.password_updated_at)


def register_app(name: str, redirect_uris: list[str], scope: str, website: str | None) -> tuple[OAuthApp, str]:
    """A new app, with the secret it is given once."""
    client_secret = new_secret()
    registered = OAuthApp(client_id=secrets.token_urlsafe(24), client_secret_hash=digest(client_secret), name=name,
                          website=website, redirect_uris='\n'.join(redirect_uris), scope=scope)
    db.session.add(registered)
    db.session.commit()
    return registered, client_secret


def issue_app_password(user: User, name: str) -> str:
    """A new app password: a token of the scope `gpodder` alone, with no refresh, of an app named `name` with no
    redirect, so that settings lists it as an app and revokes it as one.
    """
    registered, _secret = register_app(name, [], GPODDER_SCOPE, None)
    access, _refresh = issue_token(registered, user, GPODDER_SCOPE, with_refresh=False)
    return access


def issue_code(registered: OAuthApp, user: User, redirect_uri: str, scope: str, code_challenge: str | None,
               code_challenge_method: str | None) -> str:
    """Make and store an authorization code, and give its raw value."""
    raw = new_secret()
    store_code(raw, registered, user, redirect_uri, scope, code_challenge, code_challenge_method)
    return raw


def store_code(raw: str, registered: OAuthApp, user: User, redirect_uri: str, scope: str, code_challenge: str | None,
               code_challenge_method: str | None) -> None:
    """Store a code Authlib made, bound to this domain, its app, its redirect and its PKCE challenge."""
    db.session.add(OAuthCode(code_hash=digest(raw), app_id=registered.id, user_id=user.id, redirect_uri=redirect_uri,
                             scope=scope, code_challenge=code_challenge,
                             code_challenge_method=code_challenge_method, domain=here()))
    db.session.commit()


def code_for(registered: OAuthApp, raw: str) -> OAuthCode | None:
    """The unexpired code `raw` names, if this app was given it."""
    if not raw:
        return None
    return OAuthCode.query.filter(OAuthCode.code_hash == digest(raw), OAuthCode.app_id == registered.id,
                                  OAuthCode.domain == here(),
                                  OAuthCode.created_at > utcnow() - timedelta(seconds=CODE_LIFETIME_SECONDS)).first()


def issue_token(registered: OAuthApp, user: User | None, scope: str,
                with_refresh: bool = True) -> tuple[str, str | None]:
    """A new access token, and its refresh token unless `with_refresh` is False."""
    access = new_secret()
    refresh = new_secret() if with_refresh else None
    store_token(registered, user, scope, access, refresh)
    return access, refresh


def store_token(registered: OAuthApp, user: User | None, scope: str, access: str, refresh: str | None) -> OAuthToken:
    """Store a token pair already made, bound to this domain."""
    token = OAuthToken(app_id=registered.id, user_id=user.id if user else None, access_token_hash=digest(access),
                       refresh_token_hash=digest(refresh) if refresh else None, scope=scope, domain=here())
    db.session.add(token)
    db.session.commit()
    return token


def token_for(raw: str) -> OAuthToken | None:
    """The unrevoked token whose access token is `raw`, issued on this domain."""
    if not raw:
        return None
    return OAuthToken.query.filter(OAuthToken.access_token_hash == digest(raw), OAuthToken.domain == here(),
                                   OAuthToken.revoked_at.is_(None)).first()


def refresh_token_for(raw: str) -> OAuthToken | None:
    """The unrevoked token whose refresh token is `raw`, issued on this domain."""
    if not raw:
        return None
    return OAuthToken.query.filter(OAuthToken.refresh_token_hash == digest(raw), OAuthToken.domain == here(),
                                   OAuthToken.revoked_at.is_(None)).first()


def revoke(token: OAuthToken) -> None:
    """End `token`, and the refresh token in the same row."""
    token.revoked_at = utcnow()
    db.session.commit()


def claim(token: OAuthToken) -> bool:
    """End `token` if nothing has yet, in one statement: of two requests racing to refresh it, one gets True."""
    claimed = db.session.execute(update(OAuthToken).where(OAuthToken.id == token.id, OAuthToken.revoked_at.is_(None))
                                 .values(revoked_at=utcnow())).rowcount == 1
    db.session.commit()
    return claimed


def authorised_apps(user: User) -> list[dict]:
    """The apps `user` has an unrevoked token for: each with every scope its tokens hold, when it was first allowed
    and when last used, newest first."""
    apps = {}
    for token in OAuthToken.query.filter(OAuthToken.user_id == user.id, OAuthToken.revoked_at.is_(None)):
        entry = apps.setdefault(token.app_id, {'app': token.app, 'scopes': set(), 'since': token.created_at,
                                               'last_used': None})
        entry['scopes'].update(token.scope.split())
        entry['since'] = min(entry['since'], token.created_at)
        if token.last_used_at and (entry['last_used'] is None or token.last_used_at > entry['last_used']):
            entry['last_used'] = token.last_used_at
    return sorted(apps.values(), key=lambda entry: entry['since'], reverse=True)


def revoke_app_for(user: User, app_id: int) -> None:
    """End every token `user` gave app `app_id`, and any code not yet exchanged."""
    db.session.execute(update(OAuthToken).where(OAuthToken.user_id == user.id, OAuthToken.app_id == app_id,
                                                OAuthToken.revoked_at.is_(None)).values(revoked_at=utcnow()))
    OAuthCode.query.filter(OAuthCode.user_id == user.id, OAuthCode.app_id == app_id).delete()
    db.session.commit()


def _derived(purpose: str) -> str:
    """A value fixed for this domain, made from the site's secret key, so the local client needs no stored secret."""
    key = str(current_app.config['SECRET_KEY']).encode()
    return hmac.new(key, f'{purpose}:{here()}'.encode(), sha256).hexdigest()


def local_client_id() -> str:
    """The client_id of this domain's PeerTube local client, the only one the password grant takes."""
    return PEERTUBE_LOCAL_CLIENT_PREFIX + _derived('peertube-client-id')[:40]


def local_client() -> tuple[OAuthApp, str]:
    """This domain's PeerTube local client and its secret, which PeerTube hands to anyone who asks: the password is the
    credential. Made the first time it is asked for, and the same every time after.
    """
    client_id, secret = local_client_id(), _derived('peertube-client-secret')
    found = OAuthApp.query.filter_by(client_id=client_id).first()
    if found is None:
        db.session.add(OAuthApp(client_id=client_id, client_secret_hash=digest(secret), name='PeerTube',
                                redirect_uris='', scope=LOCAL_CLIENT_SCOPE))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
        found = OAuthApp.query.filter_by(client_id=client_id).one()
    if not found.check_client_secret(secret):   # The site's secret key has changed since it was made
        found.client_secret_hash = digest(secret)
        db.session.commit()
    return found, secret
