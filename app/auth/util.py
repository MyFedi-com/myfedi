from __future__ import annotations

import random
import string
import secrets
from datetime import datetime, timedelta
from functools import partial
from typing import Any
from unicodedata import normalize

import httpx
import pyotp
from flask import current_app, flash, g, make_response, redirect, request, session, url_for
from flask_babel import _
from flask_login import current_user, login_user
from markupsafe import Markup
from sqlalchemy import and_, false, func, not_, true
from werkzeug.datastructures import MultiDict
from wtforms import Label
from wtforms.validators import Length, Optional

from app import plugins
from app.extensions import cache, db
from app.activitypub.util import users_total
from app.auth.forms import ADDRESS_REFUSED, LoginForm, RegistrationForm, account_with_address, name_in_use
from app.constants import NOTIF_REGISTRATION
from app.domain_config import checks_addresses, effective
from app.email import send_address_taken_email, send_password_reset_email, send_verification_email
from app.ldap_utils import sync_user_to_ldap, login_with_ldap
from app.local_names import local_named
from app.storefront import (DomainInfo, paid_registration, current_storefront, primary_domain, domain_base_url, domain_for_host, home_storefront,
                            instance_id_of, link_host, signup_open_to)
from app.permission_cache import permissions_changed
from app.models import Notification, Site, User, UserRegistration, UserTrustedDevice, utcnow, Role, \
    dummy_password_hash, verify_password_hash
from app.onion import apply_audit, is_onion_request, stamp_activity
from app.log_scrub import log_ldap_sync_failure
from app.referral import REFERRAL_MODE, record_referral, referral_discount, referral_discount_refused, \
    referral_mode_on, referrer_for, takes_referral_codes
from app.onion_account import audit_country, audit_ip, is_onion_account
from app.onion_guard import onion_login_gate, onion_login_succeeded, onion_wait_message, onion_proof_refused, prepare_onion_proof
from app.payments.code_text import normalise
from app.payments.offers import money
from app.payments.discounts import discounted, find_discount_code, usable as discount_usable
from app.payments.gifts import GiftUnavailable, checking_codes, find_gift_code, sold_on, start_gift
from app.payments.referral_note import referral_note
from app.payments.registration import registration_checkout, registration_offer, registration_tiers
from app.payments.signup_domain import account_domain
from app.payments.tier_choice import ask_in_groups, tier_name
from app.shared.sign_up_blocks import email_blocked, user_email_blocked
from app.utils import record_ip_ban, blocked_referrers, captcha_enabled, finalize_user_setup, get_request, \
    get_setting, gibberish, ip_address, is_safe_redirect_target, markdown_to_html, render_template, \
    safe_redirect_target, user_cookie_banned, user_ip_banned, log_login_failure, recipients_for, \
    actor_contains_blocked_words, get_site_as_dict, decode_captcha
from app.user_names import RESERVED_USER_NAMES, USER_NAME_CHARSET_RE, user_name_is_taken
from app.shared.tasks import task_selector
from app.tables.payments import Offer


ALPHABET = string.ascii_letters + string.digits


# Return a random string of 6 letter/digits.
def random_token(length=6) -> str:
    return ''.join(secrets.choice(ALPHABET) for _ in range(length))


def normalize_utf(username):
    return normalize('NFKC', username)


def ip2location(ip: str):
    """ city, region and country for the requester, using the ipinfo.io service """
    if ip is None or ip == '':
        return {}
    ip = '208.97.120.117' if ip == '127.0.0.1' else ip
    # test
    data = cache.get('ip_' + ip)
    if data is None:
        if not current_app.config['IPINFO_TOKEN']:
            return {}
        url = 'http://ipinfo.io/' + ip + '?token=' + current_app.config['IPINFO_TOKEN']
        # `get_country` runs on every registration and login, so an ipinfo.io outage must not raise: the country is
        # unknown
        try:
            response = get_request(url)
            data = response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return {}
        if data is None:
            return {}
        cache.set('ip_' + ip, data, timeout=86400)

    # ipinfo answers a private or reserved address with no city, region or country
    if 'country' not in data:
        return {}
    return {'city': data.get('city', ''), 'region': data.get('region', ''),
            'country': data['country'], 'postal': data.get('postal', ''),
            'timezone': data.get('timezone', '')}


def get_country(ip: str, fallback: Any = '', user=None) -> str:
    # An onion account has no country, so its address is not sent to ipinfo.
    if user is not None and is_onion_account(user):
        return fallback
    # An onion request is not geolocated: its address is the tor container's, and a country header on it was written by
    # the client, not by a CDN
    if is_onion_request():
        return fallback
    country_header = current_app.config['COUNTRY_SOURCE_HEADER']

    if country_header and country_header in request.headers:
        return request.headers[country_header]
    if ip is None or ip.strip() == '':
        return fallback

    return ip2location(ip).get('country', fallback)


def no_admins_logged_in_recently():
    """Whether nobody who may approve registrations has been seen for a week. One who has never signed in counts as
    absent."""
    a_week_ago = utcnow() - timedelta(days=7)
    for user in recipients_for('approve registrations'):
        if user.last_seen is not None and user.last_seen > a_week_ago:
            return False

    return True



def notify_admins_of_registration(application):
    """Notify admins when a registration application is ready for review"""

    # commit is needed here first so that db information available later to plugin
    db.session.commit()

    targets_data = {'gen': '0', 'application_id': application.id, 'user_id': application.user_id}

    recipients = recipients_for('approve registrations', on=db.session.get(User, application.user_id))

    for admin in recipients:
        notify = Notification(title='New registration',
                              url=f'/admin/approve_registrations?account={application.user_id}', user_id=admin.id,
                              author_id=application.user_id, notif_type=NOTIF_REGISTRATION,
                              subtype='new_registration_for_approval',
                              targets=targets_data)
        admin.unread_notifications += 1
        db.session.add(notify)

    plugins.fire_hook("new_registration_for_approval", application)


def create_registration_application(user, answer):
    """Create a UserRegistration application with proper status based on email verification"""
    # Set status to -1 if email verification needed, 0 if not
    status = -1 if requires_email_verification(user) else 0
    application = UserRegistration(user_id=user.id, answer=answer, status=status)
    db.session.add(application)

    # Only notify admins if application is ready for review (status >= 0)
    if status >= 0:
        notify_admins_of_registration(application)

    return application

def invalid_login_message():
    """One answer for every way a login can fail, so it never tells which accounts exist.

    The reset link is shown for every failure, so it distinguishes nothing.
    """
    return Markup(_('Invalid user name or password. If you have forgotten your '
                    'password you can <a href="/auth/reset_password_request">'
                    'reset it</a>.'))


def handle_abandoned_open_instance():
    if g.site.registration_mode == "Open" and no_admins_logged_in_recently():
        # `g.site` is a transient copy built from get_site_as_dict(), so the row itself is written and the memo cleared
        g.site.registration_mode = "Closed"
        site = db.session.get(Site, 1)
        if site is not None and site.registration_mode == "Open":
            site.registration_mode = "Closed"
            db.session.commit()
            cache.delete_memoized(get_site_as_dict)


def register_on_paid_domain(form):
    """/register where it costs a first fee, for any of the domain's tiers. Only the site's Closed mode closes it:
    payment is the gate, so no application question applies, and money isn't taken for an application an admin may
    refuse. The account belongs to the tier's sign-up domain (account_domain), where its name must be free; with a code,
    which may give another tier than the one chosen, that is asked once the code is known.

    It does not reach OAuth, LDAP or a directory's password. An admin's gift code admits for free on any
    domain that sells its tier, a discount code takes money off, and with referral codes on, a referral code admits
    with what it gives there; an empty one means paying.
    """
    offer = registration_offer()
    tiers = registration_tiers()
    tier_groups = False
    here = current_storefront()
    referral = referral_mode_on(g.site) and takes_referral_codes(here)
    if g.site.registration_mode != 'Closed' and offer is not None:
        form.question.validators = [Optional(), Length(max=512)]
        form.question.flags.required = False   # set when the form was made, and the browser checks it first
        form.question.label = Label('question', _('Referral or gift code, if you have one. Leave it empty to pay instead.')
                                    if referral else _('Gift code, if you have one. Leave it empty to pay instead.'))
        if not g.site.tos_url or not g.site.tos_url.strip():
            del form.terms
        form.tier.choices = [(tier.id, _('%(tier)s, %(price)s for a %(period)s', tier=tier.title,
                                         period=_('year') if tier.interval == 'year' else _('month'),
                                         price=money(tier.amount_minor, tier.currency))) for tier in tiers]
        if request.method == 'GET':
            asked = request.args.get('offer', type=int)
            form.tier.data = asked if any(tier.id == asked for tier in tiers) else None
        tier_groups = ask_in_groups(form, tiers, offer)
        if request.method == 'GET':
            form.tier.data = form.tier.data or offer.id
            form.question.data = normalise(request.args.get('ref') or request.args.get('code'))
        page = partial(render_registration_form, form, paid_offer=offer, tiers=tiers, tier_groups=tier_groups)
        chosen = registration_offer(form.tier.data) if form.tier.data else offer
        form.name_domain, form.check_name = account_domain(chosen, here), not (form.question.data or '').strip()
        if request.method == 'POST' and not onion_proof_refused(form, 'register') and form.validate_on_submit():
            if not form.check_name:
                with checking_codes():
                    gift = find_gift_code(form.question.data)
                discount = find_discount_code(form.question.data) if gift is None else None
                if gift is not None and sold_on(gift, here):
                    return _join(form, page, account_domain(db.session.get(Offer, gift.offer_id), here), gift=gift)
                if gift is not None:
                    form.question.errors = list(form.question.errors) + [_('That code cannot be used on this site.')]
                    return page()
                if discount is not None:
                    if chosen.id == (form.tier.data or offer.id) and discounted(discount, chosen) is not None:
                        return _join(form, page, form.name_domain, paid=True, tier=chosen, discount=discount)
                    form.question.errors = list(form.question.errors) + [_('That code cannot be used for this tier.')]
                    return page()
                if referral:
                    # A referral code that gives a discount admits a paying account with it held; any other goes the
                    # referral path: free, with its gift, or refused if the code is wrong
                    referrer = referrer_for(form.question.data, here)
                    discount = referral_discount(referrer, here) if referrer is not None else None
                    if discount is not None:
                        if chosen.id == (form.tier.data or offer.id) and discount_usable(discount) \
                                and form.name_domain.id == here.id \
                                and not referral_discount_refused(referrer, here) \
                                and discounted(discount, chosen) is not None:
                            return _join(form, page, here, paid=True, tier=chosen, discount=discount, referrer=referrer)
                        db.session.rollback()   # ends referrer_for's row lock
                        form.question.errors = list(form.question.errors) + [_('That code cannot be used for this tier.')]
                        return page()
                    return _join(form, page, here)
                form.question.errors = list(form.question.errors) + [_('Invalid code')]
                return page()
            if chosen.id != (form.tier.data or offer.id):
                if tier_groups:
                    form.tier_name.errors = [_('That tier is not sold for that period with that payment method.')]
                else:
                    form.tier.errors = list(form.tier.errors) + [_('Choose one of the tiers.')]
            else:
                return process_registration_form(form, paid=True, tier=chosen, home=form.name_domain)
    return render_registration_form(form, paid_offer=offer, tiers=tiers, tier_groups=tier_groups)


def _join(form, page, home: DomainInfo, **admitted):
    """Register with a code, on `home`, the domain it turned out to make the account on: back to `page` with the reason
    when the name is taken there, else on with what the code `admitted` (process_registration_form)."""
    if (taken := name_in_use(form.user_name.data, home)) is not None:
        db.session.rollback()   # ends the code's row lock
        form.user_name.errors = [*form.user_name.errors, taken]
        return page()
    return process_registration_form(form, home=home, **admitted)


def process_registration_form(form, paid=False, tier=None, gift=None, discount=None, referrer=None, home=None):
    """Make the account a valid `form` asks for, or refuse it: a reserved or blocked name, a blocked address, referrer or
    country. `home` is the domain it will belong to, the one registered on without it; both domains' blocked countries
    count."""
    # One reserved-name list, shared with the OAuth signup path
    disallowed_usernames = RESERVED_USER_NAMES
    ip = ip_address()
    # An onion account has no country and is never looked up
    country = '' if current_storefront().is_onion else get_country(ip)

    if is_invalid_email_or_username(form, disallowed_usernames):
        return redirect(url_for("auth.register"))

    if actor_contains_blocked_words(form.user_name.data):
        flash(_("Sorry, this username pattern is not allowed."), "error")
        return redirect(url_for("auth.register"))

    if is_restricted_by_referrer():
        return redirect_with_session_cookie("auth.please_wait")

    if is_country_blocked(country, home):
        return render_template("generic_message.html", title=_("Application declined"),
                               message=_("Sorry, we are not accepting registrations from your country."))

    if paid:
        if user_ip_banned() or user_cookie_banned():   # an account that could never log in shouldn't be charged for
            return render_template("generic_message.html", title=_("Application declined"),
                                   message=_("Sorry, we are not accepting registrations from you."))
        return register_new_user(form, ip, country, referrer=referrer, paid=True, tier=tier, discount=discount,
                                 home=home)

    if gift is not None:
        return register_new_user(form, ip, country, gift=gift, home=home)

    referrer = None
    if referral_mode_on(g.site):
        # Without a code that works here and now, no account at all. One message for every failure (unknown, revoked,
        # capped, another domain's), so it tells nobody which codes exist.
        referrer = referrer_for(form.question.data, current_storefront())
        if referrer is None:
            form.question.errors = list(form.question.errors) + [_("Invalid referral code")]
            return render_registration_form(form)

    return register_new_user(form, ip, country, referrer)


def is_invalid_email_or_username(form, disallowed_usernames):
    """The web form's check: flashes the refusal and answers True, else False."""
    refusal = email_or_username_refusal(form, disallowed_usernames)
    if refusal is not None:
        flash(refusal, "error")
        return True
    return False


def email_or_username_refusal(form, disallowed_usernames):
    """Why `form`'s name or address may not register, or None. Shared by the web form and the API.

    A filled honeypot (`hp_field`) is refused, and never skips the other checks.
    """
    if form.hp_field.data:
        return _("Sorry, we could not register you.")
    if form.real_email.data.lower().startswith(("postmaster@", "abuse@", "noc@")):
        return str(ADDRESS_REFUSED)
    if form.user_name.data in disallowed_usernames:
        return _("Sorry, you cannot use that user name")
    if email_blocked(form.real_email.data):
        return str(ADDRESS_REFUSED)
    return None


def redirect_with_session_cookie(route):
    response = make_response(redirect(url_for(route)))
    response.set_cookie("sesion", "17489047567495", expires=datetime(year=2099, month=12, day=30))
    return response


def is_restricted_by_referrer():
    for referrer in blocked_referrers():
        if referrer in session.get("Referer", ""):
            flash(_("Registration not allowed based on your referrer."), "error")
            return True
    return False


def is_country_blocked(country, home=None):
    """Whether this domain, or `home`, the one the account will belong to, declines registrations from `country`."""
    if not country:
        return False

    blocked_countries = get_setting("auto_decline_countries", "").split("\n")
    if home is not None:
        blocked_countries += (effective(home)["auto_decline_countries"] or "").split("\n")
    return any(
        country_code.strip().upper() == country.upper()
        for country_code in blocked_countries
    )


def register_new_user(form, ip, country, referrer=None, paid=False, tier=None, gift=None, discount=None, home=None):
    verification_token = random_token(16)
    form.user_name.data = form.user_name.data.strip()
    normalize_username(form)

    try:
        user = create_new_user(form, ip, country, verification_token, referrer, pending=paid, gift=gift, home=home)
    except GiftUnavailable:
        flash(_('Invalid code'), 'error')
        return redirect(url_for('auth.register'))

    if paid:
        user.pending_offer_id = tier.id if tier else None
        user.pending_promo_code_id = discount.id if discount else None
        db.session.commit()
        return registration_checkout(user)

    if home is not None and home.id != current_storefront().id:
        flash(_('Your account is %(account)s. Use that name to log in here.', account=user.lemmy_link()))

    if requires_email_verification(user):
        mail_new_account(user, form.real_email.data)

    if not requires_email_verification(user):   # else its first login writes it (log_user_in), once it may be used
        sync_user_with_ldap(user, form.password.data)

    if requires_approval(user):
        return handle_user_application(user, form)

    if requires_email_verification(user):
        return redirect(url_for("auth.check_email"))

    finalize_user_registration(user, form)
    return redirect(url_for("auth.filter_selection"))


def normalize_username(form):
    before_normalize = form.user_name.data
    form.user_name.data = normalize_utf(form.user_name.data)
    if before_normalize != form.user_name.data:
        flash(
            _(
                "Your username contained special letters so it was changed to %(name)s.",
                name=form.user_name.data,
            ),
            "warning",
        )


def create_new_user(form, ip, country, verification_token, referrer=None, pending=False, gift=None, home=None):
    """The account `form` asks for, on `home` or, without it, on the domain registered on.

    Where its address already has an account (and the form did not say so:
    forms.tells_taken_address), it is made without an address. It can then never be verified, so never used, but its
    name is taken and its password answers "check your email", as any unverified account's, so whoever signed up can't
    tell that the address was taken."""
    storefront = home or current_storefront()
    address_taken = account_with_address(form.real_email.data) is not None
    user = User(
        user_name=form.user_name.data,
        title=form.user_name.data,
        email=None if address_taken else form.real_email.data,
        verification_token=verification_token,
        verified=not pending and not checks_addresses(storefront),
        registration_pending_since=utcnow() if pending else None,
        instance_id=instance_id_of(storefront),
        site_domain_id=storefront.id,
        banned=user_ip_banned() or user_cookie_banned(),
        email_unread_sent=False,
        referrer=session.get("Referer", ""),
        alt_user_name=gibberish(random.randint(8, 20)),
        font=get_font_preference(),
        timezone=form.timezone.data,
        language_id=g.site.language_id
    )
    apply_audit(user, 'ip_address', audit_ip(user, ip))
    apply_audit(user, 'ip_address_country', audit_country(user, country))
    if current_app.config['CONTENT_WARNING']:
        user.hide_nsfw = 0
    
    user.set_password(form.password.data)

    db.session.add(user)
    if referrer is not None:
        try:
            record_referral(referrer, user)   # one commit with the account, while referrer_for's row lock is held
        except GiftUnavailable:
            db.session.rollback()
            raise
        session.pop('referral_code', None)
    if gift is not None:   # one commit with the account too, under the code's lock
        db.session.flush()
        if start_gift(user, gift, commit=False) is None:
            db.session.rollback()
            raise GiftUnavailable()
    db.session.commit()
    return user


def create_new_user_from_ldap(user_name, email, password, ip):

    user = User(
        user_name=user_name,
        title=user_name,
        email=email,
        verified=True,
        instance_id=instance_id_of(primary_domain()),
        site_domain_id=primary_domain().id,
        banned=False,
        email_unread_sent=False,
        referrer=session.get("Referer", ""),
        alt_user_name=gibberish(random.randint(8, 20)),
        font=get_font_preference(),
        language_id=g.site.language_id
    )
    stamp_activity(user)
    apply_audit(user, 'ip_address', audit_ip(user, ip))
    if current_app.config['CONTENT_WARNING']:
        user.hide_nsfw = 0
    user.set_password(password)

    db.session.add(user)
    db.session.commit()
    finalize_user_setup(user)
    if users_total() == 0:
        user.roles.append(Role.admin())
        db.session.commit()
        permissions_changed(user.id)   # an is_admin() answer cached during signup is not read again
    return user


def get_font_preference():
    if "Windows" in request.user_agent.string:
        return "inter"  # Default to "Inter" font for better Windows rendering
    return ""


def requires_email_verification(user):
    """Whether `user` must still prove their address, as their home domain asks, whichever domain they are on."""
    return checks_addresses(user.home_domain()) and not user.verified


def mail_new_account(user, address: str) -> None:
    """The email a sign-up sends to `address`: the check of the new account, or, for one made without its address
    (create_new_user), word to the account that has it."""
    if user.email is None:
        send_address_taken_email(account_with_address(address))
    else:
        send_email_verification(user)


def send_email_verification(user):
    send_verification_email(user)
    if current_app.debug:
        with home_storefront(user):
            current_app.logger.info("Verify account:" +
                                    url_for("auth.verify_email", token=user.verification_token, _external=True))


def requires_approval(user):
    """Whether an admin has to accept the new account `user`, as its home domain asks."""
    rules = effective(user.home_domain())
    return rules["registration_mode"] == "RequireApplication" and rules["application_question"]


def handle_user_application(user, form):
    application = create_registration_application(user, form.question.data)
    db.session.commit()

    if get_setting("ban_check_servers", ""):

        task_selector("check_application", application_id=application.id)

    return redirect(
        url_for("auth.check_email")
        if requires_email_verification(user)
        else url_for("auth.please_wait")
    )


def finalize_user_registration(user, form):
    if user.verified and not user.waiting_for_approval():
        finalize_user_setup(user)
        login_user(user, remember=True)


def register_from_api(data: dict) -> dict:
    """POST /api/alpha/user/register's answer (register_user_from_api)."""
    return register_user_from_api(data)[1]


def register_user_from_api(data: dict, address_checked: bool = False, captcha_checked: bool = False) -> tuple:
    """Register an account from an app's JSON body.

    The web form's rules, applied to that body: the same `RegistrationForm` validates the name, address and password,
    then the same gates run in the same order as `process_registration_form`. The differences: registering is agreeing
    to the terms (apps show them, as Lemmy's do); the captcha comes as captcha_uuid and captcha_answer from GET
    /user/get_captcha; the onion refuses, because its proof-of-work and wait step are the web form's; and the account is
    never logged in: a jwt is returned instead, when the account is usable.

    Answers the new account, Lemmy's {jwt, registration_created, verify_email_sent}, and whether the account may act
    (its address checked, no application waiting, not banned), which is when a token is handed out. A refusal is a bare
    `Exception`, which the API's error handler answers as a 400 with that message (app/api/alpha/__init__.py); a
    subclass would be a 500.

    `address_checked`: the caller had a code mailed to the address come back (Pixelfed's in-app sign-up), so the account
    starts verified; `captcha_checked`: the caller's own web step asked the captcha.
    """
    storefront = current_storefront()
    if storefront.is_onion or is_onion_request():
        raise Exception('registration_closed')
    referral = referral_mode_on(g.site)
    mode = g.site.registration_mode
    if mode == 'Closed' or not signup_open_to(storefront, referral) or \
            (mode == 'RequireApplication' and not g.site.application_question):
        raise Exception('registration_closed')
    handle_abandoned_open_instance()

    form = RegistrationForm(formdata=MultiDict({
        'user_name': data.get('username') or '', 'real_email': data.get('email') or '',
        'password': data.get('password') or '', 'password2': data.get('password_verify') or '',
        'question': data.get('answer') or '', 'hp_field': data.get('honeypot') or '', 'timezone': 'UTC',
    }), meta={'csrf': False})
    del form.terms
    if 'captcha' in form:   # hasattr would still see the class attribute
        del form.captcha   # checked below from the JSON body: CaptchaField reads request.form
    if mode == 'Open':
        del form.question
    if not form.validate():
        field, errors = next(iter(form.errors.items()))
        raise Exception(f'{field}: {errors[0]}')
    if captcha_enabled() and not captcha_checked and \
            not decode_captcha(data.get('captcha_uuid'), data.get('captcha_answer')):
        raise Exception('captcha_incorrect')
    if address_checked and account_with_address(form.real_email.data) is not None:
        raise Exception(f'real_email: {ADDRESS_REFUSED}')

    form.user_name.data = normalize_utf(form.user_name.data.strip())
    refusal = email_or_username_refusal(form, RESERVED_USER_NAMES)
    if refusal is None and actor_contains_blocked_words(form.user_name.data):
        refusal = _("Sorry, this username pattern is not allowed.")
    if refusal is not None:
        raise Exception(str(refusal))
    ip = ip_address()
    country = get_country(ip)
    if is_country_blocked(country):
        raise Exception('registration_declined')
    referrer = None
    if referral:
        referrer = referrer_for(form.question.data, storefront)
        if referrer is None:
            raise Exception('invalid_referral_code')

    try:
        user = create_new_user(form, ip, country, random_token(16), referrer)
    except GiftUnavailable:   # rolled back already
        raise Exception('invalid_referral_code')
    if address_checked and not user.verified:   # a code mailed to the address came back: the link's own proof
        user.verified = True
        db.session.commit()
    verify_email_sent = bool(requires_email_verification(user))
    if verify_email_sent:
        mail_new_account(user, form.real_email.data)
    if not verify_email_sent:
        sync_user_with_ldap(user, form.password.data)
    application = None
    if requires_approval(user):
        application = create_registration_application(user, form.question.data)
        db.session.commit()
        if get_setting("ban_check_servers", ""):
            task_selector("check_application", application_id=application.id)
    elif user.verified:
        finalize_user_setup(user)
    usable = bool(user.verified and application is None and not user.banned)
    return user, {'jwt': user.encode_jwt_token() if usable else None, 'registration_created': application is not None,
                  'verify_email_sent': verify_email_sent}, usable


def oauth_on_this_domain(provider) -> bool:
    """The provider's login is set up for the domain this request came to: its `<PROVIDER>_OAUTH_FOR_DOMAINS` names it,
    or is empty (every domain). Elsewhere the provider would refuse the redirect_uri, which names this domain."""
    listed = {name.strip().lower() for name in current_app.config.get(f"{provider.upper()}_OAUTH_FOR_DOMAINS", '').split(',')}
    listed.discard('')
    return not listed or current_storefront().domain.lower() in listed


def oauth_client_id(provider):
    """The provider's client id, which is what the login and registration pages test to offer its button; empty on
    the onion, where the redirect_uri would name the onion host to the provider, and on a domain it is not set up
    for (oauth_on_this_domain)."""
    if is_onion_request() or not oauth_on_this_domain(provider):
        return ''
    return current_app.config[f"{provider.upper()}_OAUTH_CLIENT_ID"]


def tiers_elsewhere(tiers, tier_groups: bool) -> dict[str, str]:
    """Each tier, called what the form calls it, whose accounts belong to another domain than this: that domain's
    host."""
    here = current_storefront()
    homes = [(tier_name(tier) if tier_groups else tier.title, account_domain(tier, here)) for tier in tiers]
    return {name: link_host(home) for name, home in homes if home.id != here.id}


def render_registration_form(form, paid_offer=None, tiers=(), tier_groups=False):
    """The registration page: open, by application or code, paid for with `tiers`, or closed."""
    paid = paid_registration(current_storefront())
    registration_open = paid_offer is not None if paid \
        else signup_open_to(current_storefront(), referral_mode_on(g.site))
    if not paid and g.site.registration_mode in ("RequireApplication", REFERRAL_MODE) and g.site.application_question:
        form.question.label = Label("question", markdown_to_html(g.site.application_question))
    if not paid and (g.site.tos_url is None or not g.site.tos_url.strip()):
        del form.terms

    note = referral_note(form.question.data, current_storefront(), tiers, tier_groups) if paid_offer is not None else None
    return render_template("auth/register.html", title=_("Register"), form=form, site=g.site, referral_note=note,
                           registration_open=registration_open, paid_offer=paid_offer, tiers=tiers,
                           tier_groups=tier_groups, elsewhere=tiers_elsewhere(tiers, tier_groups),
                           paid_price=money(paid_offer.amount_minor, paid_offer.currency) if paid_offer else None,
                           onion_proof=prepare_onion_proof(form, 'register'),
                           instance_chooser_enabled=get_setting('enable_instance_chooser', False),
                           #google_oauth=current_app.config["GOOGLE_OAUTH_CLIENT_ID"],
                           mastodon_oauth='' if paid else oauth_client_id("mastodon"),
                           discord_oauth='' if paid else oauth_client_id("discord"))


def redirect_next_page():
    # `?next=` is attacker-supplied, so it gets the same origin check as every other redirect target; an empty urlsplit
    # netloc is not enough, as browsers also leave the site for `///evil.example` and `/\evil.example`
    return redirect(safe_redirect_target(request.args.get("next"), url_for("main.index")))


def process_login(form: LoginForm):
    ip = ip_address()
    username = form.user_name.data.strip()
    password = form.password.data.strip()

    gate = onion_login_gate(username, find_user(username) if is_onion_request() else None)
    if gate.wait:
        flash(onion_wait_message(gate.wait), 'error')
        return redirect(url_for("auth.login"))
    # The account is in hidden backoff: the whole normal flow runs (lookups, directory bind, hash check, the same
    # messages), told to refuse at the points where it would accept, so it answers and costs as a wrong password
    refuse = gate.hidden

    # attempt authentication with LDAP first (if enabled), then fall back to local
    user = None
    ldap_sync = True

    if current_app.config['LDAP_READ_ENABLE']:
        user = validate_user_ldap_login(username, password, ip, refuse=refuse)
        if user is False:
            # The directory authenticated them but the account is refused: banned, deleted, or a name that cannot be a
            # local account. A local password does not overrule that.
            return redirect(url_for("auth.login"))
        if user is not None:  # LDAP authentication succeeded
            ldap_sync = False  # setting it to false avoids writing to LDAP later on

    if user is None:
        # Either LDAP is disabled or LDAP auth failed - try local authentication
        user = find_user(username)
        if not user:
            # A wrong password's hash work, or the time taken tells which names have accounts
            verify_password_hash(dummy_password_hash(), password)
            log_login_failure()
            flash(invalid_login_message(), "error")
            return redirect(url_for("auth.login"))

        if not validate_user_login(user, password, ip, refuse=refuse):
            return redirect(url_for("auth.login"))

    onion_login_succeeded(username, user)

    if user.registration_pending_since is not None:   # not logging in: back to the fee, to finish joining
        return registration_checkout(user)

    if requires_email_verification(user):
        return redirect(url_for("auth.check_email"))

    if user.waiting_for_approval():
        return redirect(url_for("auth.please_wait"))

    if user.totp_secrets.count() and not user_has_trusted_device(user):
        # The password was right; the second factor is asked on its own page, which logs in (finish_totp_login)
        session['totp_login_user_id'] = user.id
        return redirect(url_for("auth.totp_login", next=safe_redirect_target(request.args.get("next"), "") or None))

    return log_user_in(user, form, ip, get_country(ip, user=user), ldap_sync=ldap_sync)


def split_handle(typed: str, storefront: DomainInfo) -> tuple[str, DomainInfo | None]:
    """The user name and the hosted domain a typed login name means: a bare name is on `storefront`, `name@host` is on
    the domain `host` (None when this site does not host it). A leading `@` is dropped."""
    typed = typed.strip().removeprefix('@')
    name, at, host = typed.rpartition('@')
    if not at:
        return typed, storefront
    return name, domain_for_host(host)


def reached_by_email():
    """Which accounts an email address may name at a login: not one whose address is still to be checked, which is
    reached by its name alone. Otherwise signing up with an address and then logging in with it would tell whether
    another account has it. One waiting for its first fee is reached, to finish joining (its form says a taken address
    is taken: forms.tells_taken_address)."""
    if not get_setting('email_verification', True):
        return true()
    return not_(and_(User.verified.is_(False), User.registration_pending_since.is_(None)))   # no OR: see find_user


def find_user_lookups(user_name, storefront: DomainInfo | None = None):
    """The three queries `find_user` runs, in precedence order: user name, email, profile URL."""
    typed = user_name.strip()
    name, domain = split_handle(typed, storefront or current_storefront())
    local = and_(User.ap_id.is_(None), User.deleted.is_(False))
    # A domain this site does not host has no accounts, but its lookups run all the same
    by_name = and_(User.deleted.is_(False), local_named(User, name, domain)) if domain else false()
    # Equality, not ILIKE: in a pattern a typed '%' or '_' is a wildcard, so '%' would find some account
    by_profile = (User.deleted.is_(False) &
                  (func.lower(User.ap_profile_id) == f"{domain_base_url(domain)}/u/{name}".lower())) if domain else false()
    return (User.query.filter(by_name),
            User.query.filter(local, func.lower(User.email) == func.lower(typed), reached_by_email()),
            User.query.filter(by_profile))


def find_user(user_name, storefront: DomainInfo | None = None):
    """The account a typed login identifier names: a local user name on the storefront's domain (or the domain a full
    handle names), else a local email anywhere on the site (both case-insensitive), else the profile URL for the name
    on that domain. All three lookups run every time, or the query count would tell which names have accounts; each has
    its own lower() index (idx_user_user_name_lower, idx_user_email_lower, idx_user_ap_profile_id_lower), which one OR
    across them could not use."""
    by_name, by_email, by_profile = (query.first() for query in find_user_lookups(user_name, storefront))
    return by_name or by_email or by_profile


def validate_user_login(user, password, ip, refuse=False):
    if user.deleted:
        log_login_failure()
        flash(invalid_login_message(), "error")
        return False

    if not user.check_password(password, refuse=refuse):
        log_login_failure()
        # One message whether or not the account has a password, or exists at all
        flash(invalid_login_message(), "error")
        return False

    # The ban is tested after the password, or the ban message would tell a caller which accounts exist and are banned
    return refuse_if_banned(user, ip)


def refuse_if_banned(user, ip):
    """Whether `user` may log in by everything but the password: bans, a disabled login and a blocked address. Flashes
    the reason and returns False when not. The password and LDAP logins both ask it."""
    if not user.is_ban_exempt() and (user.banned or user_ip_banned() or user_cookie_banned()):
        handle_banned_user(user, ip)
        return False

    if user.login_disabled:
        flash(_('Your login has been disabled.'), 'error')
        return False

    if user_email_blocked(user):
        flash(invalid_login_message(), 'error')
        return False

    return True


def validate_user_ldap_login(user_name: str, password: str, ip: str, refuse: bool = False):
    """The account a successful directory bind resolves to.

    None when LDAP did not authenticate, so the caller tries a local password; **False** when it did but the account
    may not be let in, which a local password must not override.
    """
    name, domain = split_handle(user_name, current_storefront())
    if domain is None:   # not a handle of a hosted domain: an email, which any storefront takes
        domain = primary_domain()
    elif not domain.is_primary:   # directory accounts belong to the primary domain only
        return None
    else:
        user_name = name
    result = login_with_ldap(user_name, password)
    if result is False or refuse:   # refuse: the bind is tried all the same, and its answer is not taken
        return None   # no message: the local password is tried next, and says so if that is wrong too

    user = find_user(user_name, domain)
    if user is None:
        if not can_be_a_local_user_name(user_name):
            flash(_('Login failed'))
            return False
        user = create_new_user_from_ldap(user_name, result, password, ip)

    if not refuse_if_banned(user, ip):
        return False

    return user


def can_be_a_local_user_name(user_name):
    """Whether a directory name may be written into a local account: the charset an actor URL and a feed
    regex need, not a reserved name, and not one any account holds, a deleted one included.

    A name that fails is refused rather than altered, or the next login would not find the account this one created.
    """
    return bool(USER_NAME_CHARSET_RE.match(user_name)) and \
        user_name not in RESERVED_USER_NAMES and \
        not user_name_is_taken(user_name, primary_domain().id)


def handle_banned_user(user, ip):
    flash(_("You have been banned."), "error")
    response = make_response(redirect(url_for("auth.login")))

    if user.banned and not is_onion_request() and not is_onion_account(user):   # or a blocklist's row made the ban's
        record_ip_ban(ip, f"{user.user_name} used new IP address")

    response.set_cookie("sesion", "17489047567495", expires=datetime(year=2099, month=12, day=30))
    return response


def user_has_trusted_device(user) -> bool:
    token = request.cookies.get('trusted_device')
    if not token:
        return False
    device = UserTrustedDevice.query.filter_by(user_id=user.id, token=token).first()
    if device is None:
        return False
    if device.expires_at and device.expires_at < utcnow():
        return False
    device.last_used_at = utcnow()
    db.session.commit()
    return True


def finish_totp_login(user, trust_device=False):
    login_user(user, remember=True)
    ip = ip_address()
    update_user_session(user, ip, get_country(ip, user=user))
    response = make_response(redirect(determine_next_page()))
    configure_bandwidth_cookies(response, g.low_bandwidth)
    if trust_device:
        token = random_token(64)
        db.session.add(UserTrustedDevice(user_id=user.id, token=token,
                                          user_agent=request.headers.get('User-Agent', '')[:150],
                                          expires_at=utcnow() + timedelta(days=3000)))
        db.session.commit()
        response.set_cookie('trusted_device', token, expires=datetime(year=2099, month=12, day=30),
                            httponly=True, samesite='Lax')
    return response


def log_user_in(user, form, ip, country, ldap_sync=True):
    login_user(user, remember=True)
    update_user_session(user, ip, country, form.timezone.data)
    if ldap_sync:
        sync_user_with_ldap(user, form.password.data)

    next_page = determine_next_page()
    response = make_response(redirect(next_page))
    configure_bandwidth_cookies(response, form.low_bandwidth_mode.data)
    return response


def update_user_session(user, ip, country, timezone=None):
    stamp_activity(user)
    apply_audit(user, 'ip_address', audit_ip(user, ip))
    if user.timezone is None and timezone:
        user.timezone = timezone
    apply_audit(user, 'ip_address_country', audit_country(user, country or user.ip_address_country))
    db.session.commit()


def sync_user_with_ldap(user, password):
    if paid_registration(user.home_domain()):   # the directory is no way round a domain's fee
        return
    try:
        sync_user_to_ldap(user.user_name, user.email, password.strip())
    except Exception as e:
        log_ldap_sync_failure(user.user_name, e)


def determine_next_page():
    next_page = request.args.get("next")
    if not is_safe_redirect_target(next_page):
        next_page = url_for(
            "auth.filter_selection" if not current_user.finished_onboarding else "main.index"
        )
    return next_page


def configure_bandwidth_cookies(response, low_bandwidth_mode):
    mode = "1" if low_bandwidth_mode else "0"
    response.set_cookie("low_bandwidth", mode, expires=datetime(year=2099, month=12, day=30))


def render_login_form(form):
    # Only this domain is named: one storefront's login page does not say which other domains belong with it
    login_hint = None if current_storefront().is_primary else \
        _('A bare user name logs in to an account on %(domain)s. Account from another of our sites? Log in as '
          'name@its-domain.', domain=current_storefront().domain)
    return render_template("auth/login.html", title=_("Login"), form=form, login_hint=login_hint,
                           onion_proof=prepare_onion_proof(form, 'login'),
                           google_oauth=oauth_client_id("google"),
                           mastodon_oauth=oauth_client_id("mastodon"),
                           discord_oauth=oauth_client_id("discord"))


def reset_address_allowed(email: str) -> bool:
    """Whether a password reset may be asked for `email`: never for a role address (postmaster@, abuse@, noc@)."""
    return not email.strip().lower().startswith(('postmaster@', 'abuse@', 'noc@'))


def password_reset_requested(email: str) -> None:
    """Send the reset link to the local account `email` names, if one does and the address is allowed. Answers nothing,
    so that no caller can tell which addresses have accounts."""
    if not reset_address_allowed(email):
        return
    user = User.query.filter(func.lower(User.email) == func.lower(email.strip())).filter_by(ap_id=None, deleted=False)\
        .first()
    if user is not None:
        send_password_reset_email(user)


def confirm_email(user: User) -> None:
    """`user`'s address is verified: a new token, an application waiting for it goes to the admins, and a brand new
    account is set up. The caller refuses a banned account first. Asked by the emailed link and by Lemmy's
    verify_email."""
    user.verified = True
    user.verification_token = random_token(16)
    application = UserRegistration.query.filter_by(user_id=user.id, status=-1).first()
    if application:
        application.status = 0
        notify_admins_of_registration(application)
    db.session.commit()
    # Only a brand new account is set up: one whose address changed keeps its keys
    if not user.waiting_for_approval() and user.private_key is None:
        finalize_user_setup(user)


def request_new_address(user: User, address: str) -> None:
    """`user` asks to have `address` instead of theirs. The link that changes it goes to that address, and until it is
    opened and confirmed (give_new_address) the account keeps the one it has. If another account has it, that account's
    holder is told instead. The caller answers the same either way."""
    holder = user.other_holder_of(address)
    if holder is not None:
        send_address_taken_email(holder, changing=True)
    else:
        send_verification_email(user, new_address=address)


def new_address_in(user: User, token: str) -> str | None:
    """The address the link request_new_address sent may give `user`. None if the link is not (or no longer) good, the
    account may not use it (banned, or not paid for), or the address was taken or blocked since."""
    address = user.address_from_change_token(token)
    if address is None or user.banned or user.registration_pending_since is not None \
            or user.another_account_using_email(address) or email_blocked(address):
        return None
    return address


def give_new_address(user: User, address: str) -> None:
    """`address` (new_address_in) is `user`'s now, and verified."""
    user.email = address
    confirm_email(user)
    if not paid_registration(user.home_domain()):
        try:
            sync_user_to_ldap(user.user_name, user.email, None)
        except Exception as e:
            log_ldap_sync_failure(user.user_name, e)


def totp_matched(user: User, code: str) -> bool:
    """Whether `code` is a current code of one of `user`'s two-factor secrets (a step either way allowed, as the web's
    login asks); the one it matched records its use. The web's two-factor login and Lemmy's login ask it."""
    for totp_secret in user.totp_secrets:
        if pyotp.TOTP(totp_secret.get_secret()).verify(code, valid_window=1):
            totp_secret.last_used_at = utcnow()
            db.session.commit()
            return True
    return False


def resend_verification(user) -> None:
    """The emailed check sent to `user` again, with a token made for it if it has none (the web's resend page, and a
    Mastodon app's emails/confirmations). Raises what sending raises."""
    if not user.verification_token:
        user.verification_token = random_token(16)
        db.session.commit()
    send_email_verification(user)


def verification_resent(email: str) -> None:
    """The emailed check sent again to the local account that has this address, if one does, else nothing, so the
    caller answers the same either way and tells nobody which addresses have accounts. Asked by the web's resend page
    (auth.resend_email) and Lemmy's resend_verification_email. Raises what sending raises."""
    user = User.query.filter(func.lower(User.email) == func.lower(email.strip())).filter_by(
        ap_id=None, deleted=False, registration_pending_since=None).first()
    if user is not None:
        resend_verification(user)
