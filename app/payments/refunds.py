"""What a member who cancels is owed: their membership runs to the end of its current subscription month, and the rest
of a year they paid for is refunded pro rata, with what is left of any year or bitcoin month paid for that it followed.
Moving to a higher tier can leave something to refund too (app/payments/credits.py). Refunds are made by hand at the
payment provider, so the admins and the holders of `manage monetization` are told the amount, and the member sees it
too."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.extensions import db
from app.constants import NOTIF_DEFAULT
from app.models import Notification, User
from app.tables.payments import MemberSubscription, Offer, Payment, TierCredit
from app.organizer_reward import PAYING_PROVIDERS
from app.payments.ending import months_after
from app.payments.holding import PERIOD_DAYS, SAME_CHECKOUT, capped
from app.payments.offers import money
from app.utils import recipients_for

SUBTYPE = 'yearly_refund_due'
_TICK = timedelta(microseconds=1)


@dataclass(frozen=True)
class RefundDue:
    """What is owed for the unused part of a plan, or of several in one currency. `unused_from` is the cancelled end and
    `paid_through` the end of the (last) period that was paid for, both in naive UTC. `payment_id` is the payment it
    comes from, where that is one."""
    amount_minor: int
    currency: str
    unused_from: datetime
    paid_through: datetime
    payment_id: int | None = None


def settled_payment(subscription: MemberSubscription) -> Payment | None:
    """The newest payment that settled for this subscription: for its offer, from its provider, made since it began (its
    first is recorded just before it), as `holding._paid_for` counts one."""
    return Payment.query.filter(Payment.user_id == subscription.user_id, Payment.offer_id == subscription.offer_id,
                                Payment.provider_kind == subscription.provider_kind, Payment.status == 'paid',
                                Payment.created_at >= subscription.created_at - SAME_CHECKOUT) \
        .order_by(Payment.created_at.desc(), Payment.id.desc()).first()


def payment_for(row: MemberSubscription) -> Payment | None:
    """The settled payment for the period `row` is in. A prepaid period has one of its own, by the same reference."""
    if row.current_period_end is None:
        return settled_payment(row)
    return Payment.query.filter_by(provider_kind=row.provider_kind, provider_reference=row.provider_reference,
                                   user_id=row.user_id, status='paid').first()


def value_of(payment: Payment) -> int:
    """What a payment was worth, in its minor unit: the money, and any time on a lower tier that it took as credit."""
    credit = TierCredit.query.filter_by(payment_id=payment.id).first()
    return payment.amount_minor + (credit.amount_minor if credit is not None else 0)


def paid_plans(user: User) -> list[tuple[MemberSubscription, Offer | None]]:
    """The account's active paid subscriptions, newest first, each with its offer: what an admin may end after refunding
    it in full where the provider does not say so."""
    rows = MemberSubscription.query.filter(MemberSubscription.user_id == user.id, MemberSubscription.status == 'active',
                                           MemberSubscription.provider_kind.in_(PAYING_PROVIDERS)) \
        .order_by(MemberSubscription.created_at.desc(), MemberSubscription.id.desc()).all()
    return [(row, db.session.get(Offer, row.offer_id) if row.offer_id is not None else None) for row in rows]


def refund_due(subscription: MemberSubscription, offer: Offer | None, since: datetime | None = None) -> RefundDue | None:
    """The pro-rated refund for what is left of the period paid for after `subscription`'s cancelled end, or None: not
    cancelled, a month not bought ahead, nothing left over, or no payment for it settled. A year runs back twelve months
    from what it is paid through; the amount is what was last paid for it (a first payment's discount included), with
    any credit that payment took for time on a lower tier. For a period that a later one followed, pass the later one's
    cancelled end as `since`: only what was still held of it is owed."""
    unused_from = since or subscription.ends_at
    paid_through = subscription.current_period_end or subscription.renews_at
    if offer is None or unused_from is None or paid_through is None:
        return None
    if offer.interval == 'year':
        began = months_after(paid_through, -12)
    elif subscription.current_period_end is not None and offer.interval in PERIOD_DAYS:
        began = paid_through - timedelta(days=PERIOD_DAYS[offer.interval])
        # Thirty days can outlast the calendar month a lone one is cancelled to: that is no month bought ahead
        if since is None and began <= subscription.created_at + SAME_CHECKOUT:
            return None
    else:
        return None
    held_through = capped(subscription, paid_through) if since is not None else paid_through
    if held_through <= unused_from:
        return None
    # Never the offer's price, or a deferred first charge would be owed a year nobody paid for
    payment = payment_for(subscription)
    if payment is None or not payment.amount_minor or not payment.currency:
        return None
    amount, currency = value_of(payment), payment.currency
    unused = held_through - max(unused_from, began)
    minor = amount * (unused // _TICK) // ((paid_through - began) // _TICK)
    return RefundDue(minor, currency, unused_from, paid_through, payment.id) if minor > 0 else None


def by_currency(dues: list[RefundDue]) -> list[RefundDue]:
    """`dues` of one cancellation added up, one for each currency, in the order first met."""
    totals = {}
    for due in dues:
        sofar = totals.get(due.currency)
        totals[due.currency] = due if sofar is None else \
            RefundDue(sofar.amount_minor + due.amount_minor, due.currency, due.unused_from,
                      max(sofar.paid_through, due.paid_through))
    return list(totals.values())


def tell_refund_due(user: User, subscription: MemberSubscription, due: RefundDue, moved_up: bool = False) -> None:
    """Tell the admins, and the holders of `manage monetization` instance-wide or on the member's domain, what to
    refund: for a cancelled plan or, with `moved_up`, for time on a lower tier that the higher tier's price could
    not take off. In the caller's transaction."""
    amount = money(due.amount_minor, due.currency)
    why = 'Moved to a higher tier' if moved_up else 'Plan cancelled'
    title = f'{why}: refund {amount} to {user.user_name}'[:150]
    targets = {'gen': '0', 'user_id': user.id, 'subscription_id': subscription.id, 'amount_minor': due.amount_minor,
               'currency': due.currency, 'unused_from': due.unused_from.isoformat(),
               'paid_through': due.paid_through.isoformat()}
    for admin in recipients_for('manage monetization', on=user):
        db.session.add(Notification(title=title, url=f'/admin/users?search={user.user_name}', user_id=admin.id,
                                    author_id=user.id, notif_type=NOTIF_DEFAULT, subtype=SUBTYPE, targets=targets))
        admin.unread_notifications += 1
