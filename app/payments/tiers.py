"""Which of two offers in a group is the higher tier. Models only, so the adapters and `holding` can ask it.

A tier's offers share the part of their titles before the first comma or bracket (`tier_name`), and one tier is higher
than another when it costs more a month.
"""
import re

from app.tables.payments import Offer

MONTHS = {'month': 1, 'year': 12}


def tier_name(offer: Offer) -> str:
    """The tier an offer's title names: what stands before its first comma or bracket."""
    return re.split(r'[,(]', offer.title, maxsplit=1)[0].strip()


def _monthly_price(offer: Offer) -> float:
    """The most that `offer`'s tier costs a month in its currency, over every period it is sold for: a year's price is
    lower a month, and must not make a tier look like a lower one."""
    name = tier_name(offer)
    prices = [other.amount_minor / MONTHS[other.interval]
              for other in Offer.query.filter_by(kind='subscription', active=True, offer_group=offer.offer_group)
              if other.amount_minor is not None and other.interval in MONTHS
              and (other.currency or '').lower() == (offer.currency or '').lower() and tier_name(other) == name]
    return max(prices, default=offer.amount_minor / MONTHS[offer.interval])


def higher(offer: Offer, than: Offer | None) -> bool:
    """Whether `offer` is a higher tier than `than`, so that moving to it starts and is charged at once. False for the
    same tier in another period or by another provider, and where either has no price to compare. In another currency
    the two can't be compared, which counts as higher: nothing is then given without a charge."""
    if not _comparable(offer, than) or tier_name(offer) == tier_name(than):
        return False
    if (offer.currency or '').lower() != (than.currency or '').lower():
        return True
    return _monthly_price(offer) > _monthly_price(than)


def lower(offer: Offer, than: Offer | None) -> bool:
    """Whether `offer` is a lower tier than `than`, so that moving to it waits until what is held of `than` runs out."""
    return _comparable(offer, than) and (offer.currency or '').lower() == (than.currency or '').lower() \
        and higher(than, offer)


def _comparable(offer: Offer, other: Offer | None) -> bool:
    """Whether both have a price for a period this site can put by the month."""
    return other is not None and all(one.amount_minor is not None and one.interval in MONTHS for one in (offer, other))
