import re
from random import randint

from flask import flash, g, redirect, request, url_for, session, current_app
from flask_babel import _
from flask_login import login_user, current_user
from sqlalchemy import func

from app.extensions import db, oauth
from app.auth.forms import ADDRESS_REFUSED
from app.auth.util import create_registration_application, get_country, handle_banned_user
from app.models import User, utcnow
from app.storefront import current_storefront, primary_domain, instance_id_of, public_registration_open
from app.referral import record_referral, referral_mode_on, referrer_for
from app.onion import apply_audit, stamp_activity
from app.onion_account import audit_country, audit_ip
from app.shared.tasks import task_selector
from app.shared.sign_up_blocks import email_blocked, user_email_blocked
from app.utils import render_template, actor_contains_blocked_words, finalize_user_setup, get_setting, gibberish, \
    ip_address, user_cookie_banned, user_ip_banned
from app.user_names import RESERVED_USER_NAMES, user_name_is_taken


def is_country_blocked(country: str) -> bool:
    """
    Checks if the user's country is blocked based on IP or settings.
    """
    if country:
        for country_code in get_setting('auto_decline_countries', '').split('\n'):
            if country_code.strip().upper() == country.upper():
                return True
    return False


def refuse_new_oauth_account():
    """A response when OAuth may not create an account here, otherwise None. OAuth makes default-domain accounts
    only, so a new one is refused on any other storefront, and on the primary one when registration is closed to
    the public. An existing account's login is not asked this."""
    if referral_mode_on(g.site):
        # Spec 2026-10-31 RC5: only with the code a referral link left in the session, valid for a default-domain
        # account (RC10) -- OAuth makes no other kind
        if not current_storefront().is_primary or oauth_referrer() is None:
            flash(_('Account registrations need a referral code. Open your referral link, then sign up.'), 'error')
            return redirect(url_for('auth.login'))
        return None
    if not current_storefront().is_primary or not public_registration_open(primary_domain()):
        flash(_('Account registrations are currently closed.'), 'error')
        return redirect(url_for('auth.login'))
    return None


def oauth_referrer():
    """The referrer whose code the session holds, if it may be used for a default-domain account now; else None."""
    return referrer_for(session.get('referral_code'), primary_domain())


def handle_user_verification(user, oauth_id_key, token, ip, country, user_info):
    """
    Handles user verification and registration logic.
    """
    if not user:
        email = user_info.get('email')
        username = user_info.get('username', '')

        # Mastodon's `accounts/verify_credentials` gives no email (D1143).
        if not email:
            flash(_('That account did not give us an email address, so it '
                    'cannot be used to sign up here.'), 'error')
            return redirect(url_for('auth.login'))

        refusal = refuse_banned_visitor(email)  # D1142
        if refusal is not None:
            return refusal

        # Check if an account with this email already exists
        # Otherwise
        if email_already_registered(email):
            flash(str(ADDRESS_REFUSED), 'error')
            return redirect(url_for('auth.login'))

        refusal = refuse_new_oauth_account()
        if refusal is not None:
            return refusal

        # Register a new user
        user = initialize_new_user(email, username, oauth_id_key, user_info, ip, country)
        if g.site.registration_mode == 'RequireApplication' and g.site.application_question:
            task_selector('check_application', application_id=user.registration_application.id)
            return redirect(url_for('auth.please_wait'))
        # Where the local registration path sends a new account too.
        return redirect(url_for('auth.filter_selection'))
    else:
        # Handle existing user
        return finalize_user_login(user, token, ip, country)


def email_already_registered(email):
    """Whether an account already holds this address (D1141).

    Login by email, the reset-password request and the resend-verification form all look an account up by address and
    take the first, so two accounts must never share one.
    """
    return User.query.filter(func.lower(User.email) == func.lower(email.strip())).first() is not None


def refuse_banned_visitor(email: str | None = None):
    """A response when this visitor may not register (banned by IP address or cookie, or the address is blocked),
    otherwise None (D1142). Both new-account sites call it."""
    if user_ip_banned() or user_cookie_banned():
        flash(_('You have been banned.'), 'error')
        return redirect(url_for('auth.login'))
    if email and email_blocked(email):   # an admin refuses the address or its domain (app.shared.sign_up_blocks)
        flash(str(ADDRESS_REFUSED), 'error')
        return redirect(url_for('auth.login'))
    return None


def initialize_new_user(email, username, oauth_id_key, user_info, ip, country):
    """
    Creates and registers a new user.
    """
    user = User(
        user_name=find_new_username(email),
        email=email,
        title=username,
        verified=True,
        verification_token='',
        instance_id=instance_id_of(primary_domain()),
        site_domain_id=primary_domain().id,
        banned=user_ip_banned() or user_cookie_banned(),
        alt_user_name=gibberish(randint(8, 20)),
    )
    apply_audit(user, 'ip_address', audit_ip(user, ip))
    apply_audit(user, 'ip_address_country', audit_country(user, country))
    if user.title is None or user.title.strip() == '':  # ensure user has a display name. Sometimes OAuth doesn't give us one
        user.title = user.user_name
    if current_app.config['CONTENT_WARNING']:
        user.hide_nsfw = 0
    setattr(user, oauth_id_key, user_info['id'])  # Assign OAuth provider ID
    db.session.add(user)
    if referral_mode_on(g.site):
        referrer = oauth_referrer()   # asked by refuse_new_oauth_account already; asked again for the row lock
        if referrer is None:
            db.session.rollback()
            raise ValueError('referral-mode OAuth signup without a usable referral code')
        record_referral(referrer, user)
        session.pop('referral_code', None)
    db.session.commit()

    # Handle registration mode requiring applications
    if g.site.registration_mode == 'RequireApplication' and g.site.application_question:
        user.registration_application = create_registration_application(user, f"Signed in with {oauth_id_key.title()}")
        db.session.commit()
        return user
    else:
        # Finalize registration and log user in
        finalize_user_setup(user)
        login_user(user, remember=True)
        return user


def get_token_and_user_info(provider, user_info_endpoint):
    """
    Retrieve OAuth token and user information for the provider.
    """
    try:
        oauth_provider = getattr(oauth, provider, None)
        if not oauth_provider:
            raise ValueError(f"OAuth provider '{provider}' is not configured.")

        token = oauth_provider.authorize_access_token()

        resp = oauth_provider.get(user_info_endpoint, token=token)
        return token, resp.json()
    except Exception:
        return None, None


def current_user_is_banned():
    """
    Check if the current user is banned.
    """
    if not current_user.is_authenticated:
        return False
    return current_user.banned or user_ip_banned() or user_cookie_banned()


def current_user_is_deleted():
    """
    Check if the current user account is deleted.
    """
    if not current_user.is_authenticated:
        return False
    return current_user.deleted


def can_user_register():
    """
    Check if the user can register or login based on the site's registration mode.
    """
    if g.site.registration_mode == 'Closed':
        flash(_('Account registrations are currently closed.'), 'error')
        return redirect(url_for('auth.login'))
    if g.site.registration_mode == 'RequireApplication' and not g.site.application_question:
        flash(_('Account registrations are currently closed.'), 'error')
        return redirect(url_for('auth.login'))
    if is_country_blocked(get_country(ip_address())):
        flash(_('Application declined'), 'error')
        return render_template('generic_message.html', title=_('Application declined'),
                               message=_('Sorry, we are not accepting registrations from your country.'))
    return True


def handle_oauth_authorize(provider, user_info_endpoint, oauth_id_key, form_class=None):
    """
    Generalized handler for OAuth authorize routes.
    """
    token, user_info = get_token_and_user_info(provider, user_info_endpoint)
    if not token or not user_info:
        flash(_('Login failed due to a problem with the OAuth server.'), 'error')
        return redirect(url_for('auth.login'))

    can_user_authenticate = can_user_register()
    if can_user_authenticate is not True:
        return can_user_authenticate

    ip = ip_address()
    user = User.query.filter(getattr(User, oauth_id_key) == user_info['id']).first()
    country = get_country(ip, user=user)
    if user:
        if not user.is_ban_exempt() and (user.banned or user_ip_banned() or user_cookie_banned()):
            return handle_banned_user(user, ip)
        elif user.login_disabled or user_email_blocked(user):   # an admin's disable or address block
            flash(_('Your login has been disabled.'), 'error')
            return redirect(url_for('auth.login'))
        elif user.deleted:
            flash(_('This account has been deleted.'), 'error')
            return redirect(url_for('auth.login'))

    if not user:
        form = form_class() if form_class else None
        # For providers requiring a registration form
        if form_class and (request.method == "GET" or not form.validate_on_submit()):
            # session['code'] = request.args.get('code')
            session["user_info"] = user_info
            return render_template(f'auth/{provider}_authorize.html', form=form, user_info=user_info)

    return handle_user_verification(user, oauth_id_key, token, ip, country, user_info)


def finalize_user_login(user, token, ip, country):
    """
    Performs final steps of logging in a user once verified.
    """
    stamp_activity(user)
    apply_audit(user, 'ip_address', audit_ip(user, ip))
    apply_audit(user, 'ip_address_country', audit_country(user, country))
    db.session.commit()

    login_user(user, remember=True)
    return redirect(url_for('main.index' if user.finished_onboarding else 'auth.filter_selection'))


def find_new_username(email: str) -> str:
    """The user name an OAuth signup gets: the email's local part, made to meet the rules
    `RegistrationForm.validate_user_name` enforces (D1139, D1140). A name taken already gets a random number, and when
    those are taken too, a random name."""
    base = re.sub(r'[^a-z0-9_]', '', email.lower().split('@')[0])
    # Length(min=3) is the form's rule. A base that fails it, the reserved list or the blocked words is replaced
    # outright.
    if len(base) < 3 or base in RESERVED_USER_NAMES or \
            actor_contains_blocked_words(base):
        base = gibberish(10)

    candidate = base
    for _attempt in range(1000):
        if not user_name_is_taken(candidate, primary_domain().id):
            return candidate
        candidate = base + str(randint(1, 1000))
    for _attempt in range(10):
        candidate = gibberish(10)
        if not user_name_is_taken(candidate, primary_domain().id):
            return candidate
    raise RuntimeError('No free user name was found')
