"""What a referral code gives, in words: for the visitor joining with it, on the registration page, and for the member
who hands it out, on their referral page (app/user/referrals.py)."""
from dataclasses import dataclass

from flask import g
from flask_babel import _

from app.extensions import db
from app.payments.discounts import discounted
from app.payments.offers import money, period_text
from app.payments.signup_domain import account_domain
from app.payments.tier_choice import METHODS
from app.payments.tiers import tier_name
from app.referral import referral_mode_on, signup_benefit
from app.storefront import DomainInfo
from app.tables.payments import Offer, PromoCode
from app.utils import get_setting


@dataclass(frozen=True)
class ReferralNote:
    """What auth/_referral_note.html shows. A gift has `gift`, its length and tier, alone. A discount has `off`, and in
    `prices` a line for each choice on the form that it takes money off; `partly` says there are choices it does not."""
    gift: str | None = None
    off: str | None = None
    prices: tuple[str, ...] = ()
    partly: bool = False


def off_text(discount: PromoCode) -> str:
    """What a discount code takes off, in words: '20% off', '$5.00 off'."""
    if discount.kind == 'percent':
        return _('%(percent)d%% off', percent=discount.percent)
    return _('%(amount)s off', amount=money(discount.amount_minor, get_setting('payment_currency') or 'usd'))


def gift_text(offer: Offer, periods: int) -> str:
    """A gift's length and tier, in words: '1 month of Gold, free'."""
    return _('%(length)s of %(tier)s, free', length=period_text(periods, offer.interval), tier=offer.title)


def _price_line(name: str, tier: Offer, first_minor: int) -> str:
    """A choice's first payment and the price after it."""
    first, full = money(first_minor, tier.currency), money(tier.amount_minor, tier.currency)
    if tier.interval == 'year':
        return _('%(tier)s: %(first)s for the first year, then %(full)s a year', tier=name, first=first, full=full)
    return _('%(tier)s: %(first)s for the first month, then %(full)s a month', tier=name, first=first, full=full)


def referral_note(text: str | None, here: DomainInfo, tiers: list[Offer], tier_groups: bool) -> ReferralNote | None:
    """The note for the code `text` in a paid domain's registration form, whose choices are `tiers`, asked in groups or
    as one list. None for any text that is not a referral code that would be accepted now, whatever the reason, so the
    page says no more about a code than registering with it would. Commits: reading a code's benefit may store it."""
    benefit = signup_benefit(text, here) if referral_mode_on(g.site) else None
    note = None
    if benefit is not None and benefit.offer is not None:
        note = ReferralNote(gift=gift_text(benefit.offer, benefit.periods))
    elif benefit is not None:
        first = {tier.id: discounted(benefit.discount, tier) for tier in tiers if account_domain(tier, here).id == here.id}
        taken = [tier for tier in tiers if first.get(tier.id) is not None]
        partly = len(taken) < len(tiers)

        def name(tier: Offer) -> str:
            if not tier_groups:
                return tier.title
            return f'{tier_name(tier)} ({METHODS[tier.provider_kind]})' if partly else tier_name(tier)

        if taken:
            lines = dict.fromkeys(_price_line(name(tier), tier, first[tier.id]) for tier in taken)
            note = ReferralNote(off=off_text(benefit.discount), prices=tuple(lines), partly=partly)
    db.session.commit()
    return note
