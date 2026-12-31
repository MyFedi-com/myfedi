"""What a member holds now in an offer group, and until when (we never short anybody). Models only, so the adapters can
ask it without importing core."""
from datetime import datetime, timedelta

from app.extensions import db
from app.models import User, utcnow
from app.tables.payments import MemberSubscription, Offer, Payment
from app.payments.tiers import higher

SAME_CHECKOUT = timedelta(hours=1)   # a first payment is recorded just before its subscription's row


PERIOD_DAYS = {'month': 30, 'year': 365}   # a prepaid period's length


def held_in(user: User, group: str) -> list[tuple[MemberSubscription, Offer]]:
    """The member's active subscriptions in `group`, oldest first, each with its offer."""
    return [(row, offer) for row, offer in db.session.execute(
        db.select(MemberSubscription, Offer).join(Offer, MemberSubscription.offer_id == Offer.id)
        .where(MemberSubscription.user_id == user.id, MemberSubscription.status == 'active',
               Offer.offer_group == group).order_by(MemberSubscription.id))]


def held_end(row: MemberSubscription) -> datetime | None:
    """When the time paid for or given in `row` runs out, or None while nothing of it is: see `held_until`."""
    if row.current_period_end is not None:
        return capped(row, row.current_period_end)
    moments = [moment for moment in (row.renews_at, row.ends_at) if moment is not None]
    return capped(row, max(moments)) if moments and _paid_for(row) else None


def held_until(user: User, group: str) -> datetime:
    """When what `user` holds now in `group` runs out, or now if nothing. Only time paid for or given counts: a prepaid
    or gift period's end, and a renewing one's next billing date or last day once a payment for it has settled, never
    past a cancelled end. A renewing one still in its free start (a deferred first charge) counts for nothing, or
    deferrals could stack and nothing would ever be paid."""
    ends = [held_end(row) for row, _offer in held_in(user, group)]
    return max([utcnow(), *(end for end in ends if end is not None)])


def capped(row: MemberSubscription, end: datetime) -> datetime:
    """`end`, or the row's cancelled end if sooner: a cancellation ends it at its month's end, and the sweep ends it
    then, so it holds nothing after that, whatever it was paid for."""
    return min(end, row.ends_at) if row.ends_at is not None else end


def _paid_for(row: MemberSubscription) -> bool:
    """Whether a payment for this renewing subscription has settled: one for its offer from the same provider, made
    since it began (its first payment is recorded with it, so a little before counts too)."""
    return db.session.execute(db.select(Payment.id).where(
        Payment.user_id == row.user_id, Payment.offer_id == row.offer_id, Payment.provider_kind == row.provider_kind,
        Payment.status == 'paid', Payment.created_at >= row.created_at - SAME_CHECKOUT)).first() is not None


def starts_after(user: User, offer: Offer) -> datetime:
    """When time bought now of `offer` starts: when what the member holds of the same or a higher tier of its group runs
    out, or now if nothing. What they hold of a lower tier does not count: moving up starts at once, with that time
    taken off the price (app/payments/credits.py)."""
    ends = [held_end(row) for row, held in held_in(user, offer.offer_group) if not higher(offer, held)]
    return max([utcnow(), *(end for end in ends if end is not None)])


LEAST_WAIT = timedelta(hours=48)   # Stripe asks for a first charge at least this far ahead, where it waits


def waits_too_long(user: User, offer: Offer, first_charge: datetime) -> bool:
    """Whether a first charge of `offer` on `first_charge` waits for time `user` no longer holds: the plan it was to
    follow has been cancelled or refunded since the checkout, and until then `offer` would be free. A provider may
    round the time it was given, so a little later is no difference. An offer that costs nothing is never charged."""
    return offer.amount_minor != 0 and first_charge > max(starts_after(user, offer), utcnow() + LEAST_WAIT) + SAME_CHECKOUT


def first_charge_after(user, offer: Offer) -> datetime | None:
    """When a renewing tier bought by `user` should first charge, if not now: when `starts_after` says."""
    if user is None or offer.kind != 'subscription':
        return None
    until = starts_after(user, offer)
    return until if until > utcnow() else None
