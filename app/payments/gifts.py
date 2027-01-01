"""Gift codes: a code gives a free period of a tier, as a subscription of kind `gift` (adapters/gift_adapter.py), which
runs out as a prepaid one does."""
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func

from app.extensions import db, limiter
from app.models import User, utcnow
from app.tables.payments import MemberSubscription, Offer, PromoCode, PromoCodeUse
from app.payments.code_text import normalise
from app.payments.core import period_days, refresh_access, refresh_donor
from app.tier_roles import sync_tier_roles
from app.payments.discounts import DISCOUNT_KINDS
from app.payments.holding import held_end, held_in, starts_after
from app.payments.offers import tiers_on
from app.payments.signup_domain import account_domain
from app.payments.tiers import higher
from app.storefront import current_storefront, primary_domain, domain_rows, paid_registration
from app.utils import get_setting

# What a new member's referral code gets as its own: {'kind': AUTO | 'gift' | 'discount', 'offer_id', 'periods',
# 'discount_id'}. A gift's length is a number of its tier's billing periods
REFERRAL_BENEFIT_SETTING = 'referral_benefit'
AUTO = 'auto'
OWN_KINDS = ('gift', 'discount')
BENEFIT_KINDS = (AUTO, *OWN_KINDS)
# One bucket per address for every place a code is typed, so guessing is slow wherever it is tried
GIFT_CODE_LIMIT, GIFT_CODE_SCOPE = '10 per hour', 'gift_codes'


class GiftUnavailable(Exception):
    """The code could be used when found but not by the time it was: an account made with it is not made at all."""


def checking_codes():
    """The rate limit around trying a code: shared by every place a code is typed."""
    return limiter.shared_limit(GIFT_CODE_LIMIT, scope=GIFT_CODE_SCOPE)


def usable(code: PromoCode) -> bool:
    """Whether a gift code can be used now: active, a tier and a length, not expired, not used up. A member's referral
    code may take its tier and length from its benefit, so only its own limits are asked of it here."""
    if not code.active or code.kind != 'gift':
        return False
    if code.owner_id is None and (code.offer_id is None or not code.periods or code.periods <= 0):
        return False
    if code.expires_at is not None and code.expires_at <= utcnow():
        return False
    if code.max_uses is not None:
        used = db.session.execute(db.select(func.count()).select_from(PromoCodeUse)
                                  .where(PromoCodeUse.promo_code_id == code.id)).scalar()
        if used >= code.max_uses:
            return False
    return True


def find_gift_code(text: str | None) -> PromoCode | None:
    """The gift code `text` names, if it can be used now; else None, whatever the reason. Not a member's referral code:
    that admits only by the referral rules, which carry its gift (record_referral). Its row is locked until the caller's
    commit, so two uses at once cannot both slip under max_uses."""
    code = normalise(text)
    if code is None:
        return None
    row = PromoCode.query.filter_by(code=code, kind='gift', owner_id=None).with_for_update().first()
    return row if row is not None and usable(row) else None


def referral_gift_code(user: User) -> PromoCode | None:
    """`user`'s referral code as a code row, which says what joining with it gives: made on the site's default the first
    time, its code kept in step with User.referral_code (regenerating keeps its benefit). None for a member with no
    code. The caller commits."""
    if not user.referral_code:
        return None
    row = PromoCode.query.filter_by(owner_id=user.id).first()
    if row is None:
        row = PromoCode(owner_id=user.id, kind='gift', code=user.referral_code, created_at=utcnow())
        db.session.add(row)
    elif row.code != user.referral_code:
        row.code = user.referral_code
    if row.benefit not in OWN_KINDS:
        _store(row, _resolve(default_referral_choice(), user.home_domain()))
    db.session.flush()
    return row


def _store(row: PromoCode, benefit) -> None:
    """Keep `benefit` as the row's own. One that can't be had (no tier there, and the default isn't a discount) leaves
    the row without one, which refuses joining where joining is paid for."""
    if isinstance(benefit, Benefit) and benefit.discount is not None:
        row.benefit, row.offer_id, row.periods, row.discount_code_id = 'discount', None, None, benefit.discount.id
    elif isinstance(benefit, Benefit):
        row.benefit, row.offer_id, row.periods, row.discount_code_id = 'gift', benefit.offer.id, benefit.periods, None
    else:
        row.benefit, row.offer_id, row.periods, row.discount_code_id = None, None, None, None


@dataclass(frozen=True)
class Benefit:
    """What joining with a referral code gives: a free period of a tier, or a discount code."""
    offer: Offer | None = None
    periods: int | None = None
    discount: PromoCode | None = None


def referral_benefit(row: PromoCode, domain) -> Benefit | None:
    """The gift or discount a referral code's row gives on its owner's `domain`: its own. One with none of its own, or
    whose tier or discount code is gone, takes the site's default now (and keeps it: a gone choice is never taken for
    nothing, which would admit for free), and a default whose choice is gone is automatic. None only where nothing can
    be given: no tier on the domain, and the default isn't a discount."""
    if row.benefit in OWN_KINDS:
        own = _benefit_of(row.benefit, row.offer_id, row.periods, row.discount_code_id, domain)
        if own is not _GONE:
            return own
    benefit = _resolve(default_referral_choice(), domain)
    _store(row, benefit)
    return benefit


def default_referral_benefit(domain) -> Benefit | None:
    """What a new referral code on `domain` would get: the default, without making the code. A default gift of a tier
    not sold on `domain` gives what automatic gives there: a gift is a membership of the domain it admits to."""
    benefit = _resolve(default_referral_choice(), domain)
    if benefit is not None and benefit.offer is not None and not tier_sold_on(benefit.offer, domain):
        return _benefit_of(AUTO, None, None, None, domain)
    return benefit


def tier_sold_on(offer: Offer, domain) -> bool:
    """Whether a referral code can give `offer` on `domain` (`referral_tiers`)."""
    return offer.id in {tier.id for tier in referral_tiers(domain)}


def referral_tiers(domain) -> list[Offer]:
    """The tiers a referral code can give on `domain`: those whose accounts belong to the domain joined on. A referral
    code admits to that one, and gives what it gives there."""
    return [offer for offer in tiers_on(domain) if offer.signup_domain_id in (None, domain.id)]


def _resolve(chosen: dict, domain) -> Benefit | None:
    """What the site's default `chosen` gives on `domain`; the automatic gift where its tier or discount is gone."""
    default = _benefit_of(chosen.get('kind'), chosen.get('offer_id'), chosen.get('periods'), chosen.get('discount_id'),
                          domain)
    return _benefit_of(AUTO, None, None, None, domain) if default is _GONE else default


_GONE = object()


def _benefit_of(kind, offer_id, periods, discount_id, domain):
    """One choice as a Benefit: AUTO is one billing period of the cheapest tier on `domain`. None where there is no tier
    for that, and _GONE where the tier or discount code chosen is no more. `kind` must be one of BENEFIT_KINDS."""
    if kind == AUTO:
        tiers = referral_tiers(domain)
        return Benefit(offer=tiers[0], periods=1) if tiers else None
    if kind == 'gift':
        offer = db.session.get(Offer, offer_id) if offer_id else None
        if offer is None or offer.kind != 'subscription':
            return _GONE
        return Benefit(offer=offer, periods=periods or 1)
    discount = db.session.get(PromoCode, discount_id) if discount_id else None
    if discount is None or discount.kind not in DISCOUNT_KINDS or discount.owner_id is not None:
        return _GONE
    return Benefit(discount=discount)


def default_referral_choice() -> dict:
    """The site's default: a gift or a discount, or automatic. Automatic until an admin chooses, and for a setting that
    is neither."""
    chosen = get_setting(REFERRAL_BENEFIT_SETTING, None)
    if isinstance(chosen, dict) and chosen.get('kind') in BENEFIT_KINDS:
        return chosen
    return {'kind': AUTO}


def start_gift(user: User, code: PromoCode, commit: bool = True, offer: Offer | None = None,
               periods: int | None = None) -> MemberSubscription | None:
    """Give `user` the code's free period, starting when what they hold of its tier or a higher one in its group ends. A
    lower tier runs on beside it, and is what they have when the gift is over (`goes_back_to`). None if this account has used this code before. The caller has found the code (find_gift_code, or a
    referral's row under referrer_for's lock); this commits unless told not to (inside the account's own commit). A
    referral code's gift may be its default's, given as `offer` and `periods`. Its length is that many of the tier's
    billing periods, each what one payment buys."""
    # Locked and checked again at the moment of use, so that max_uses holds whatever happened since it was found
    code = PromoCode.query.filter_by(id=code.id).with_for_update().first()
    if code is None or not usable(code):
        return None
    if PromoCodeUse.query.filter_by(promo_code_id=code.id, user_id=user.id).first() is not None:
        return None
    offer = offer or db.session.get(Offer, code.offer_id)
    days = period_days(offer, periods or code.periods)
    subscription = MemberSubscription(user_id=user.id, offer_id=offer.id, provider_kind='gift',
                                      provider_reference=f'gift:{uuid.uuid4().hex}', status='active',
                                      current_period_end=starts_after(user, offer) + timedelta(days=days),
                                      created_at=utcnow())
    db.session.add(subscription)
    db.session.flush()
    db.session.add(PromoCodeUse(promo_code_id=code.id, user_id=user.id, subscription_id=subscription.id, used_at=utcnow()))
    db.session.flush()
    refresh_donor(user)
    refresh_access(user)
    sync_tier_roles(user)
    if commit:
        db.session.commit()
    return subscription


def goes_back_to(user: User, gift: MemberSubscription) -> Offer | None:
    """The lower tier `user` has when the free period `gift` is over: the highest held past its end, or that renews by
    itself. None where there is none."""
    offer, after = db.session.get(Offer, gift.offer_id), None
    for row, held in held_in(user, offer.offer_group):
        renews = row.current_period_end is None and row.ends_at is None
        if higher(offer, held) and (renews or (held_end(row) or utcnow()) > gift.current_period_end) \
                and (after is None or higher(held, after)):
            after = held
    return after


def deletable(code: PromoCode | None) -> bool:
    """Whether `code` may be deleted, by an admin or the member it was made for: a gift code an admin made. Not a
    member's referral code, which is their code (they regenerate it), nor a discount code, whose uses hold checkouts in
    progress."""
    return code is not None and code.kind == 'gift' and code.owner_id is None


def delete_gift_code(code: PromoCode) -> None:
    """Delete a gift code: it can no longer be used, and leaves every list. Whoever used it keeps the period it gave, as
    a gift subscription names no code; its uses go with it (they cascade). Locked first, so a use under way finishes
    before it goes, or finds it gone. The caller commits."""
    locked = PromoCode.query.filter_by(id=code.id).with_for_update().first()
    if locked is not None:
        db.session.delete(locked)
        db.session.flush()


def sold_on(code: PromoCode, domain) -> bool:
    """Whether an admin's gift or discount code `code` admits to `domain` at signup: joining there is paid for, and the
    tier it gives, or takes money off, is one of its membership tiers (`tiers_on`). A discount for any offer is taken
    wherever joining is paid for; whether it fits the tier chosen is asked at signup."""
    if domain.joining_stopped or not paid_registration(domain):
        return False
    if code.kind in DISCOUNT_KINDS and code.offer_id is None:
        return True
    offer = db.session.get(Offer, code.offer_id) if code.offer_id else None
    return offer is not None and offer.id in {tier.id for tier in tiers_on(domain)} \
        and account_domain(offer, domain) is not None


def join_domain(code: PromoCode):
    """The domain a link to join with `code` names: the one this request is on when the code admits there, else the
    first that it admits to, the primary domain first; None when it admits nowhere. An onion only for a request on it."""
    here = current_storefront()
    candidates = [here, primary_domain(), *(domain for domain in domain_rows() if not domain.is_onion)]
    return next((domain for domain in candidates if sold_on(code, domain)), None)
