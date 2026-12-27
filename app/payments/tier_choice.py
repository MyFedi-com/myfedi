"""Registering for a paid domain's tiers in three short questions: which tier, how often, paid how.

An offer is one tier for one period with one provider. What ties a tier's offers together is their titles up to the
first comma or bracket: 'Gold, monthly (Card)' and 'Gold, yearly (PayPal)' are both 'Gold'. Offers that this can't tell
apart, or whose price depends on how they are paid, stay one list, where each has its own title and price.
"""
import re

from flask_babel import _, lazy_gettext as _l

from app.tables.payments import Offer
from app.payments.offers import money

METHODS = {'stripe': _l('Card'), 'paypal': _l('PayPal'), 'btcpay': _l('Bitcoin')}
PERIODS = {'month': _l('Monthly'), 'year': _l('Annual')}
NO_OFFER = -1   # no offer has this id: a combination nobody sells is refused like any other wrong tier


def tier_name(offer: Offer) -> str:
    """The tier an offer's title names: what stands before its first comma or bracket."""
    return re.split(r'[,(]', offer.title, maxsplit=1)[0].strip()


def _key(offer: Offer) -> tuple[str, str, str]:
    """An offer as the answers to the three questions."""
    return tier_name(offer), offer.interval, offer.provider_kind


def groupable(tiers: list[Offer]) -> bool:
    """Whether three questions find each of `tiers`, at the price shown for it, and are shorter than the list."""
    names = {tier_name(offer) for offer in tiers}
    prices = {(tier_name(offer), offer.interval, offer.amount_minor, offer.currency) for offer in tiers}
    return len(names) < len(tiers) and all(names) \
        and all(offer.interval in PERIODS and offer.provider_kind in METHODS for offer in tiers) \
        and len({_key(offer) for offer in tiers}) == len(tiers) \
        and len(prices) == len({(name, interval) for name, interval, _amount, _currency in prices})


def _tier_label(name: str, tiers: list[Offer]) -> str:
    """A tier's choice in the first question, with the price of each period it is sold for."""
    prices = {offer.interval: money(offer.amount_minor, offer.currency) for offer in tiers if tier_name(offer) == name}
    if len(prices) == len(PERIODS):
        return _('%(tier)s: %(month)s a month or %(year)s a year', tier=name, month=prices['month'], year=prices['year'])
    if 'year' in prices:
        return _('%(tier)s: %(price)s a year', tier=name, price=prices['year'])
    return _('%(tier)s: %(price)s a month', tier=name, price=prices['month'])


def ask_in_groups(form, tiers: list[Offer], default: Offer) -> bool:
    """Fill the form's three questions from `tiers`, and its `tier` from their answers. An unanswered question takes
    `default`'s answer, except how to pay: that is the first method the tier is sold by, a card where it can be. A
    `tier` sent by id is taken as it is, and shown as the answers. False, with nothing done, where the tiers can only
    be a list."""
    if not groupable(tiers):
        return False
    form.tier_name.choices = [(name, _tier_label(name, tiers)) for name in dict.fromkeys(tier_name(o) for o in tiers)]
    form.tier_period.choices = [(key, label) for key, label in PERIODS.items() if any(o.interval == key for o in tiers)]
    form.tier_method.choices = [(key, label) for key, label in METHODS.items()
                                if any(o.provider_kind == key for o in tiers)]
    questions = (form.tier_name, form.tier_period, form.tier_method)
    if form.tier.data is None:
        method = next(kind for kind in METHODS if any(_key(o) == (*_key(default)[:2], kind) for o in tiers))
        usual = (*_key(default)[:2], method)
        answers = tuple(question.data or answer for question, answer in zip(questions, usual, strict=True))
        form.tier.data = next((offer.id for offer in tiers if _key(offer) == answers), NO_OFFER)
    else:
        answers = _key(next((offer for offer in tiers if offer.id == form.tier.data), default))
    for question, answer in zip(questions, answers, strict=True):
        question.data = answer
    return True
