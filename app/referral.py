"""Referral-code registration.

While `Site.registration_mode` is 'ReferralCode', signing up needs a valid code (a paid domain also takes payment or a
gift code) and skips the application queue. A user's code is `uuid5(NS, f"{user_name}:{nonce}")` with `NS =
uuid5(NAMESPACE_DNS, SERVER_NAME)`: the random per-user nonce is what makes it unguessable (a bare `uuid5(NS,
user_name)` can be computed by anyone), and regenerating replaces the nonce, which revokes the old code.
"""
import io
import secrets
import uuid

import segno
from flask import current_app, g, url_for
from sqlalchemy import func

from app.extensions import db
from app.models import User, utcnow
from app.tables.payments import PromoCode, PromoCodeUse, Referral
from app.payments.discounts import usable as discount_usable
from app.organizer_reward import code_quota, lifetime_cap, qualifies_for_quota
from app.payments.gifts import Benefit, GiftUnavailable, default_referral_benefit, referral_benefit, \
    referral_gift_code, start_gift, tier_sold_on, usable
from app.storefront import REFERRAL_MODE, DomainInfo, current_storefront, domain_base_url, open_registrations, \
    paid_registration, signup_open_to  # noqa: F401 (re-exported)
from app.utils import get_setting

from app.permissions import user_access
GENERATORS_SETTING = 'referral_generators'
MAX_PER_CODE_SETTING = 'referral_max_per_code'
MAX_PER_USER_SETTING = 'referral_max_per_user'
GENERATOR_CHOICES = ('admins', 'staff', 'all')
DEFAULT_GENERATORS = 'admins'
DEFAULT_PROMPT = 'Enter your referral code'


def referral_mode_on(site) -> bool:
    """Whether `site` opens accounts by referral code."""
    return site is not None and site.registration_mode == REFERRAL_MODE


def referral_namespace() -> uuid.UUID:
    """The uuid5 namespace of this site's codes, so the same name and nonce give another code elsewhere."""
    return uuid.uuid5(uuid.NAMESPACE_DNS, current_app.config['SERVER_NAME'])


def derive_code(user_name: str, nonce: str) -> str:
    """The code of a user name and nonce. To give somebody a code, call `generate_code`, which keeps the nonce."""
    return str(uuid.uuid5(referral_namespace(), f'{user_name}:{nonce}'))


def generate_code(user: User) -> str:
    """Give `user` a fresh code, replacing (and so revoking) any earlier one, its gift kept. The caller commits."""
    user.referral_nonce = secrets.token_hex(16)
    user.referral_code = derive_code(user.user_name, user.referral_nonce)
    referral_gift_code(user)
    return user.referral_code


def may_generate(user: User) -> bool:
    """Whether `user` may have a referral code: a local, verified, not banned or deleted account that the 'Who can
    generate' setting allows.
    """
    if user is None or user.ap_id is not None or user.banned or user.deleted or not user.verified:
        return False
    who = get_setting(GENERATORS_SETTING, DEFAULT_GENERATORS)
    if who == 'all':
        return True
    if who == 'staff':
        return user_access('generate referral codes', user.id)
    return user.is_admin()


def uses_of_current_code(user: User) -> int:
    """How many accounts were made with the user's current code; a revoked code's are not counted."""
    if not user.referral_code:
        return 0
    return db.session.query(func.count(Referral.id)).filter(Referral.referrer_id == user.id,
                                                            Referral.code == user.referral_code).scalar()


def lifetime_referrals(user: User) -> int:
    """How many accounts were made with any code the user has had."""
    return db.session.query(func.count(Referral.id)).filter(Referral.referrer_id == user.id).scalar()


def caps(user: User | None = None) -> tuple[int, int]:
    """(max signups per code, max referrals per user); 0 is unlimited. The site's pair, or for a member who qualifies
    for the organizer quota (app.organizer_reward) the organizer quota and lifetime cap, which only ever raise a cap:
    one the site leaves unlimited stays so, and one already higher stays as it is.
    """
    per_code, per_user = int(get_setting(MAX_PER_CODE_SETTING, 0) or 0), int(get_setting(MAX_PER_USER_SETTING, 0) or 0)
    if user is not None and qualifies_for_quota(user):
        organizer_lifetime = lifetime_cap()
        per_code = per_code and max(per_code, code_quota())
        per_user = per_user and (0 if organizer_lifetime == 0 else max(per_user, organizer_lifetime))
    return per_code, per_user


def remaining_signups(user: User) -> tuple[int | None, int | None]:
    """(signups left on the current code, signups left in total); None is unlimited. The code can never take more than
    the lifetime cap has left, so its figure is the lower of the two. Holders of 'exempt from account limits' have no
    caps.
    """
    if user_access('exempt from account limits', user.id):
        return None, None
    per_code, per_user = caps(user)
    lifetime_left = max(per_user - lifetime_referrals(user), 0) if per_user else None
    code_left = max(per_code - uses_of_current_code(user), 0) if per_code else None
    if lifetime_left is not None:
        code_left = lifetime_left if code_left is None else min(code_left, lifetime_left)
    return code_left, lifetime_left


def under_caps(user: User) -> bool:
    """Whether the current code can take another signup: the same figure the settings page shows."""
    return remaining_signups(user)[0] != 0


def normalise_code(text: str | None) -> str | None:
    """A typed code in the form it is stored in, or None for text that is no UUID."""
    try:
        return str(uuid.UUID((text or '').strip()))
    except ValueError:
        return None


def referrer_for(text: str | None, storefront: DomainInfo, lock: bool = True) -> User | None:
    """The account whose current code `text` is, if that code may be used to sign up on `storefront` now; else None.

    The referrer's row is locked until the caller's commit, so two signups at once cannot both slip under a cap. Pass
    `lock=False` only to describe a code, never to make an account with it."""
    code = normalise_code(text)
    if code is None:
        return None
    query = User.query.filter(User.referral_code == code)
    user = (query.with_for_update(of=User) if lock else query).first()
    if user is None or not may_generate(user):
        return None
    # Checked here, not left to callers, so the API and the web form refuse alike
    if not takes_referral_codes(storefront):
        return None
    return user if under_caps(user) else None


def benefit_on(referrer: User, code: PromoCode, domain: DomainInfo):
    """What `referrer`'s code row gives someone joining `domain`: its own gift or discount on the referrer's home
    domain, where it was chosen from that domain's tiers; on any other, the site's default there, worked out without
    being kept, so the code's own choice survives a use elsewhere.
    """
    benefit = referral_benefit(code, domain) if domain.id == referrer.home_domain().id \
        else default_referral_benefit(domain)
    # A gift admits as a membership of `domain`: of a tier not sold there it gives nothing, and the signup is refused,
    # rather than an account made for free on a paid domain. Not stored: a tier missing for a while (its provider down)
    # must not replace the code's own choice.
    if benefit is not None and benefit.offer is not None and not tier_sold_on(benefit.offer, domain):
        return None
    return benefit


def record_referral(referrer: User, referred: User) -> Referral:
    """Add the who-referred-whom row for `referred`, made with `referrer`'s current code, and where `referred`'s domain
    charges, the gift that code gives. A code that gives a discount gave it at registration, held for the first payment.
    Raises GiftUnavailable when the code gives nothing here, and the caller must roll the account back. The caller
    commits.
    """
    row = Referral(referrer_id=referrer.id, referred=referred, code=referrer.referral_code, created_at=utcnow())
    db.session.add(row)
    code = referral_gift_code(referrer)
    if code is None or not paid_registration(referred.home_domain()):
        return row
    benefit = benefit_on(referrer, code, referred.home_domain())
    # Nothing to give, or a gift or a discount it can no longer give, refuses the account rather than letting it in for
    # free, which complimentary membership would then make free for good
    if benefit is None or not usable(code):
        raise GiftUnavailable()
    # A discount is held for a paying account's first payment: an account made without going to payment (the API's
    # signup, which has no checkout) cannot take one, or it would be in for free
    if benefit.discount is not None and referred.registration_pending_since is None:
        raise GiftUnavailable()
    db.session.flush()   # the gift's subscription, or the use, names the new account
    if benefit.offer is not None:
        if start_gift(referred, code, commit=False, offer=benefit.offer, periods=benefit.periods) is None:
            raise GiftUnavailable()
    else:   # a use of the referral code, as a gift is
        db.session.add(PromoCodeUse(promo_code_id=code.id, user_id=referred.id, used_at=utcnow()))
    return row


def referral_discount(referrer: User, domain: DomainInfo) -> PromoCode | None:
    """The discount code `referrer`'s referral code gives on `domain`, if it gives one. No limit is asked here. The
    discount's own are the caller's to ask, since one past them refuses the registration rather than admitting for free;
    the referral code's own (its switch, last day and uses) are `referral_discount_refused`'s.
    """
    code = referral_gift_code(referrer)
    benefit = benefit_on(referrer, code, domain) if code is not None else None
    return benefit.discount if benefit is not None else None


def referral_discount_refused(referrer: User, domain: DomainInfo) -> bool:
    """Whether `referrer`'s referral code gives a discount on `domain` but is past its own limits, so the caller must
    refuse the signup. Ask it under referrer_for's lock on the referrer, so its uses can't be overtaken.
    """
    code = referral_gift_code(referrer)
    return code is not None and referral_discount(referrer, domain) is not None and not usable(code)


def signup_benefit(text: str | None, domain: DomainInfo) -> Benefit | None:
    """What joining `domain`, where joining is paid for, with the referral code `text` would give now; None for a code
    that would be refused. For telling a visitor before they join: it locks nothing, so joining asks everything again.
    The caller commits.
    """
    referrer = referrer_for(text, domain, lock=False)
    code = referral_gift_code(referrer) if referrer is not None else None
    if code is None or not usable(code):
        return None
    benefit = benefit_on(referrer, code, domain)
    if benefit is not None and benefit.discount is not None and not discount_usable(benefit.discount):
        return None
    return benefit


def takes_referral_codes(storefront: DomainInfo) -> bool:
    """Whether a referral code can be used to join on `storefront`: one whose signup a code opens. A domain where
    joining is paid for takes one too: there it admits with what it gives on that domain (`benefit_on`), and one that
    gives nothing there admits nobody.
    """
    return signup_open_to(storefront, True)


def referral_domain(user: User) -> DomainInfo:
    """The storefront `user`'s link registers people on: the one this request came in on, which is where a code makes
    the account, when it takes codes; else the referrer's home storefront.
    """
    here = current_storefront()
    return here if takes_referral_codes(here) else user.home_domain()


def referral_link(user: User, domain: DomainInfo | None = None) -> str:
    """The registration URL on `domain` (by default `referral_domain(user)`), carrying the user's code."""
    domain = domain or referral_domain(user)
    return domain_base_url(domain) + url_for('auth.register', ref=user.referral_code)


def referral_qr_svg(link: str) -> str:
    """The link as an inline SVG QR code, for the settings page."""
    return segno.make(link, error='m').svg_inline(scale=5, title='QR code', border=2, dark='#000', light='#fff')


def referral_qr_png(link: str) -> bytes:
    """The link as a PNG QR code, to download."""
    out = io.BytesIO()
    segno.make(link, error='m').save(out, kind='png', scale=8, border=2)
    return out.getvalue()


def referrals_available(user) -> bool:
    """Whether `user` gets the referral-code settings page: referral mode is on and they may generate codes."""
    return getattr(user, 'is_authenticated', False) and referral_mode_on(g.site) and may_generate(user)


def assigned_codes(user) -> list[PromoCode]:
    """The gift and discount codes an admin made for `user` to hand out, oldest first. Not referrals: ordinary codes,
    listed on the referral page. Its callers are signed in.
    """
    return PromoCode.query.filter_by(assigned_to=user.id).order_by(PromoCode.created_at, PromoCode.id).all()


def referral_page_available(user) -> bool:
    """Whether `user` gets the referral settings page: for their own referral code, or for codes made for them."""
    return referrals_available(user) or (getattr(user, 'is_authenticated', False) and user.ap_id is None
                                         and not user.deleted and db.session.query(
                                             PromoCode.query.filter_by(assigned_to=user.id).exists()).scalar())
