"""Moving to a higher tier: it starts and is charged at once, and the unused time paid for on the lower tier comes off
its first payment. Free time on the lower tier (a gift or an organizer reward) ends, worth nothing.

The credit is reserved at checkout with the price expected, as a discount code's use is, so the payment at that price is
no mismatch (core._paid). What the payment could not take off is refunded by hand: all of it for a provider that takes
no discount, for a first charge that waits, and for a price in another currency, and otherwise what is over the price.
"""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import or_

from app.extensions import db
from app.models import User, utcnow
from app.tables.payments import MemberSubscription, Offer, Payment, PromoCodeUse, TierCredit
from app.payments.discounts import NO_CODES
from app.payments.ending import months_after
from app.payments.holding import PERIOD_DAYS, capped, first_charge_after, held_end, held_in
from app.payments.refunds import RefundDue, payment_for, tell_refund_due, value_of
from app.payments.tiers import MONTHS, higher, lower

# The least Stripe charges, in the minor unit. A credit leaves this much to pay; in any other currency it is refunded
# by hand, as a charge Stripe refuses would stop the move
SMALLEST_CHARGE = {'usd': 50, 'eur': 50, 'gbp': 30}
_TICK = timedelta(microseconds=1)


@dataclass(frozen=True)
class TierMove:
    """What choosing an offer does to what the member holds in its group, for the page before paying. `credit_minor` is
    taken off the first payment, and `refunds` are what is refunded by hand, as (amount, currency). `gives_up` names the
    free time that ends, and `waits_for` the higher tier that runs on until `waits_until`: `waits_paid_yearly` where
    cancelling it instead would have the rest of its year refunded."""
    credit_minor: int = 0
    refunds: tuple[tuple[int, str], ...] = ()
    gives_up: str | None = None
    waits_for: str | None = None
    waits_until: datetime | None = None
    waits_paid_yearly: bool = False


def _unused(row: MemberSubscription, offer: Offer, now: datetime) -> tuple[int, str] | None:
    """What the time left in `row`'s own paid period is worth, pro rata, with its currency. None for nothing: free time,
    a charge still to come, or a period that has run out."""
    through = row.current_period_end or row.renews_at
    payment = payment_for(row) if through is not None else None
    if payment is None:
        return None
    start = through - timedelta(days=PERIOD_DAYS[offer.interval]) if row.current_period_end is not None \
        else months_after(through, -MONTHS[offer.interval])
    left = capped(row, through) - max(now, start)
    minor = value_of(payment) * (left // _TICK) // ((through - start) // _TICK)
    return (minor, payment.currency) if minor > 0 else None


def _lower_rows(user: User, offer: Offer) -> list[tuple[MemberSubscription, Offer]]:
    """The subscriptions a move up to `offer` uses up: the active ones of a lower tier, and the prepaid periods and card
    plans that a later one followed, which ended here with their time still to run. None unless a lower tier is held
    now."""
    if not any(higher(offer, held) for _row, held in held_in(user, offer.offer_group)):
        return []
    now = utcnow()
    followed = or_(MemberSubscription.current_period_end > now,
                   MemberSubscription.replaced_by_id.isnot(None) & (MemberSubscription.renews_at > now))
    rows = db.session.execute(
        db.select(MemberSubscription, Offer).join(Offer, MemberSubscription.offer_id == Offer.id)
        .where(MemberSubscription.user_id == user.id, Offer.offer_group == offer.offer_group,
               or_(MemberSubscription.status == 'active', (MemberSubscription.status == 'ended') & followed))
        .order_by(MemberSubscription.id))
    return [(row, held) for row, held in rows if higher(offer, held)]


def _by_payment(rows: list[tuple[MemberSubscription, Offer]], now: datetime) -> dict[int, tuple[int, str]]:
    """The unused time in `rows` by the payment it was bought with, the oldest first, as (amount, currency). Each payment
    counts once: one plan bought twice within the hour has one payment that fits both."""
    unused = {}
    for row, held in rows:
        left = _unused(row, held, now)
        if left is not None:
            unused.setdefault(payment_for(row).id, left)
    return unused


def _worth(rows: list[tuple[MemberSubscription, Offer]], now: datetime) -> Counter:
    """The unused time in `rows`, in each currency's minor unit."""
    worth = Counter()
    for minor, currency in _by_payment(rows, now).values():
        worth[currency] += minor
    return worth


def _sources(rows: list[tuple[MemberSubscription, Offer]], amount: int, currency: str, now: datetime) -> dict[str, int]:
    """Which payments a credit of `amount` came from, and how much from each: the oldest first, until it is made up."""
    sources = {}
    for payment_id, (minor, unit) in _by_payment(rows, now).items():
        if unit == currency and amount > 0:
            taken = min(minor, amount)
            sources[str(payment_id)] = taken
            amount -= taken
    return sources


def move_to(user: User | None, offer: Offer, price_minor: int | None) -> TierMove:
    """What choosing `offer` at `price_minor` (after any discount code) would do now. Changes nothing."""
    if user is None or offer.kind != 'subscription':
        return TierMove()
    now = utcnow()
    held = held_in(user, offer.offer_group)
    above = [(held_end(row), other, row) for row, other in held if lower(offer, other) and (held_end(row) or now) > now]
    waits_until, tier, kept = max(above, key=lambda entry: entry[0], default=(None, None, None))
    rows = _lower_rows(user, offer)
    worth, currency = _worth(rows, now), (offer.currency or '').lower()
    credit = 0
    if price_minor is not None and offer.provider_kind not in NO_CODES and currency in SMALLEST_CHARGE \
            and first_charge_after(user, offer) is None:
        credit = max(min(worth[currency], price_minor - SMALLEST_CHARGE[currency]), 0)
    worth[currency] -= credit
    free = next((other.title for row, other in rows if row.status == 'active' and row.current_period_end is not None
                 and row.current_period_end > now and payment_for(row) is None), None)
    return TierMove(credit, tuple((minor, unit) for unit, minor in worth.items() if minor > 0), free,
                    tier.title if tier is not None else None, waits_until,
                    kept is not None and tier.interval == 'year' and kept.ends_at is None and payment_for(kept) is not None)


def reserve_credit(user: User, offer: Offer, price_minor: int | None, code_use: PromoCodeUse | None = None) -> TierMove:
    """`move_to`, with its credit held for this checkout of `offer`. One held for an earlier checkout stays: a credit
    shrinks by the hour, and the page opened first can still be paid at its own price. Only one is ever used.
    `code_use` is the discount code reserved for the same payment. Commits."""
    move = move_to(user, offer, price_minor)
    if move.credit_minor:
        held = {'user_id': user.id, 'offer_id': offer.id, 'amount_minor': move.credit_minor,
                'expected_minor': price_minor - move.credit_minor,
                'promo_code_use_id': code_use.id if code_use is not None else None}
        if TierCredit.query.filter_by(payment_id=None, **held).first() is None:
            db.session.add(TierCredit(created_at=utcnow(), **held))
    db.session.commit()
    return move


def settle_credit(user_id: int | None, offer: Offer, amount_minor: int, payment_id: int) -> bool:
    """Whether a payment of `amount_minor` for `offer` was a reserved credit's price: if so, the credit is marked paid,
    and so is the discount code taken off with it. Not where that code has been used elsewhere since."""
    credit = TierCredit.query.filter_by(user_id=user_id, offer_id=offer.id, expected_minor=amount_minor,
                                        payment_id=None).with_for_update().first() if user_id is not None else None
    if credit is None:
        return False
    if credit.promo_code_use_id is not None:
        use = PromoCodeUse.query.filter_by(id=credit.promo_code_use_id).with_for_update().first()
        # Reserving the code again moves its one use to another checkout, and paying that one spends it
        if use.payment_id is not None or use.offer_id != offer.id \
                or use.expected_minor != credit.expected_minor + credit.amount_minor:
            return False
        use.payment_id = payment_id
    credit.payment_id = payment_id
    db.session.flush()   # the session does not autoflush, and use_up_lower looks for it in this transaction
    return True


def drop_reserved(user: User) -> None:
    """Forget the credits held for checkouts not yet paid, when what they were worth changes hands another way: a
    refund, or a credit used by another checkout. In the caller's transaction."""
    TierCredit.query.filter_by(user_id=user.id, payment_id=None).delete()


def source_refunded(user: User, payment: Payment) -> None:
    """`payment` was refunded in whole: no checkout may still take its time off, and a credit it already funded is worth
    that much less, so that the time is not paid back again with the higher tier's refund. In the caller's
    transaction."""
    drop_reserved(user)
    _shrink(TierCredit.query.filter_by(user_id=user.id).order_by(TierCredit.id).all(), payment.id, 0, 1)


def _shrink(credits: list[TierCredit], payment_id: int, now_worth: int, was_worth: int) -> None:
    """The payment is worth `now_worth` in every `was_worth` of before: so is what each credit took from it, and in turn
    what a later credit took from the payment that credit went into (two moves up)."""
    for credit in credits:
        taken = (credit.sources or {}).get(str(payment_id), 0)
        lost = taken - taken * now_worth // was_worth
        if lost:
            into = db.session.get(Payment, credit.payment_id)
            before = value_of(into)
            credit.amount_minor -= lost
            credit.sources = {**credit.sources, str(payment_id): taken - lost}
            db.session.flush()
            _shrink(credits, into.id, value_of(into), before)


def use_up_lower(user: User, offer: Offer, reference: str) -> None:
    """`offer` has started for `user`, as subscription `reference`: end the time held on lower tiers, and tell whoever
    handles payments to refund what its price did not take off. Call it before the lower tiers' rows are ended, in the
    caller's transaction."""
    rows, now = _lower_rows(user, offer), utcnow()
    worth = _worth(rows, now)
    started = MemberSubscription.query.filter_by(provider_reference=reference).one()
    credit = TierCredit.query.filter(TierCredit.user_id == user.id, TierCredit.offer_id == offer.id,
                                     TierCredit.payment_id.isnot(None), TierCredit.subscription_id.is_(None)).first()
    if credit is not None:
        credit.subscription_id = started.id
        credit.sources = _sources(rows, credit.amount_minor, (offer.currency or '').lower(), now)
        worth[(offer.currency or '').lower()] -= credit.amount_minor
    drop_reserved(user)
    through = max((row.current_period_end or row.renews_at or now for row, _lower in rows), default=now)
    for row, _lower in rows:
        row.ends_at = now   # its time is spent, so a later move up can't count it again
    for currency, minor in worth.items():
        if minor > 0:
            tell_refund_due(user, started, RefundDue(minor, currency, now, through), moved_up=True)
