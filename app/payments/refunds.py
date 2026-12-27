"""What a member who cancels a yearly plan is owed (refund policy 2026-12-18): their membership runs to the end of its
current subscription month (B6), and the rest of the year they paid for is refunded pro rata. Refunds are made by hand
at the payment provider, so the holders of `manage monetization` are told the amount, and the member sees it too."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.extensions import db
from app.constants import NOTIF_DEFAULT
from app.models import Notification, User
from app.tables.payments import MemberSubscription, Offer, Payment
from app.organizer_reward import PAYING_PROVIDERS
from app.payments.ending import months_after
from app.payments.holding import SAME_CHECKOUT
from app.payments.offers import money
from app.utils import recipients_for

SUBTYPE = 'yearly_refund_due'
_TICK = timedelta(microseconds=1)


@dataclass(frozen=True)
class RefundDue:
    amount_minor: int
    currency: str
    unused_from: datetime   # naive UTC: the cancelled end, from which the year goes unused
    paid_through: datetime  # naive UTC: the end of the year that was paid for


def settled_payment(subscription: MemberSubscription) -> Payment | None:
    """The newest payment that settled for this subscription: for its offer, from its provider, made since it began (its
    first is recorded just before it), as `holding._paid_for` counts one."""
    return Payment.query.filter(Payment.user_id == subscription.user_id, Payment.offer_id == subscription.offer_id,
                                Payment.provider_kind == subscription.provider_kind, Payment.status == 'paid',
                                Payment.created_at >= subscription.created_at - SAME_CHECKOUT) \
        .order_by(Payment.created_at.desc(), Payment.id.desc()).first()


def paid_plans(user: User) -> list[tuple[MemberSubscription, Offer | None]]:
    """The account's active paid subscriptions, newest first, each with its offer: what an admin may end after refunding
    it in full where the provider does not say so (refund policy 2026-12-18)."""
    rows = MemberSubscription.query.filter(MemberSubscription.user_id == user.id, MemberSubscription.status == 'active',
                                           MemberSubscription.provider_kind.in_(PAYING_PROVIDERS)) \
        .order_by(MemberSubscription.created_at.desc(), MemberSubscription.id.desc()).all()
    return [(row, db.session.get(Offer, row.offer_id) if row.offer_id is not None else None) for row in rows]


def refund_due(subscription: MemberSubscription, offer: Offer | None) -> RefundDue | None:
    """The pro-rated refund for the year left after `subscription`'s cancelled end, or None: not a yearly plan, not
    cancelled, nothing of its year left over, or no payment for it settled. The year runs back twelve months from what
    it is paid through; the amount is what was last paid for it (a first payment's discount included)."""
    if offer is None or offer.interval != 'year' or subscription.ends_at is None:
        return None
    paid_through = subscription.current_period_end or subscription.renews_at
    if paid_through is None or paid_through <= subscription.ends_at:
        return None
    # Never the offer's price, or a deferred first charge (PM8) would be owed a year nobody paid for (security review
    # 2026-12-18)
    payment = settled_payment(subscription)
    if payment is None or not payment.amount_minor or not payment.currency:
        return None
    amount, currency = payment.amount_minor, payment.currency
    year = paid_through - months_after(paid_through, -12)
    unused = min(paid_through - subscription.ends_at, year)
    minor = amount * (unused // _TICK) // (year // _TICK)
    return RefundDue(minor, currency, subscription.ends_at, paid_through) if minor > 0 else None


def tell_refund_due(user: User, subscription: MemberSubscription, due: RefundDue) -> None:
    """Tell the admins, and the holders of `manage monetization` instance-wide or on the member's domain, what to
    refund. In the caller's transaction."""
    amount = money(due.amount_minor, due.currency)
    title = f'Yearly plan cancelled: refund {amount} to {user.user_name}'[:150]
    targets = {'gen': '0', 'user_id': user.id, 'subscription_id': subscription.id, 'amount_minor': due.amount_minor,
               'currency': due.currency, 'unused_from': due.unused_from.isoformat(),
               'paid_through': due.paid_through.isoformat()}
    for admin in recipients_for('manage monetization', on=user):
        db.session.add(Notification(title=title, url=f'/admin/users?search={user.user_name}', user_id=admin.id,
                                    author_id=user.id, notif_type=NOTIF_DEFAULT, subtype=SUBTYPE, targets=targets))
        admin.unread_notifications += 1
