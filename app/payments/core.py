"""Writes the ledger, subscriptions and the Donor label from an adapter's neutral events, and ends, cancels and sends
reminders of subscriptions. Gifts, reward periods and complimentary membership add their own subscription rows
(gifts.py, rewards.py, app/complimentary.py).

A provider's event is applied in one transaction with a record that it was applied, so a repeated webhook does nothing.
A row's reference is unique per provider, so two events about one payment, such as a checkout and its first invoice,
make one row. What an event ends is cancelled at its provider only after that transaction commits; a member's own
cancellation asks the provider first.
"""
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import and_, or_
from sqlalchemy.dialects.postgresql import insert

from app.extensions import db
from app.complimentary import complimentary_of
from app.domain_config import checks_addresses
from app.tier_roles import sync_tier_roles
from app.constants import DONOR_WHILE_SUBSCRIBED
from app.email import send_prepaid_reminder, send_verification_email
from app.models import User, utcnow
from app.tables.payments import MemberSubscription, Offer, Payment, PaymentEvent, TierCredit
from app.payments.adapters import adapter_for
from app.payments.credits import drop_reserved, settle_credit, source_refunded, use_up_lower
from app.payments.discounts import settle
from app.payments.ending import end_at_month_end, end_now
from app.payments.holding import PERIOD_DAYS, SAME_CHECKOUT, capped, held_end, held_in, held_until, starts_after, waits_too_long
from app.payments.refunds import RefundDue, by_currency, refund_due, settled_payment, tell_refund_due
from app.payments.events import (CustomerKnown, Paid, Refunded, RenewalResumed, Renewed, SubscriptionEnded,
                                 SubscriptionStarted)
from app.payments.reward_notices import WITHDRAWN, reward_follows, tell, withdraw_rewards
from app.payments.tasks import cancel_at_provider, stop_renewal_again
from app.payments.tiers import higher, lower
from app.storefront import domain_by_id, paid_registration
from app.utils import finalize_user_setup

LEGACY_GROUP = 'legacy'
_MAX_ID = 2**31 - 1
REMINDER_DAYS = 10


def period_days(offer: Offer, periods: int) -> int:
    """How many days `periods` of the tier's billing period come to: as many payments would buy (a gift's length)."""
    return periods * PERIOD_DAYS.get(offer.interval, PERIOD_DAYS['month'])


def _row(model, row_id):
    """The row, or None for an id that names nothing. An id comes off the wire, and Postgres refuses one out of range."""
    if not isinstance(row_id, int) or isinstance(row_id, bool) or not 0 < row_id <= _MAX_ID:
        return None
    return db.session.get(model, row_id)


def _matches(offer: Offer | None, event: Paid) -> bool:
    """Whether a payment is the offer's price in its currency. Without an offer, or for one with no fixed price, any
    amount will do."""
    if offer is None or offer.amount_minor is None:
        return True
    return event.amount_minor == offer.amount_minor and event.currency.lower() == (offer.currency or '').lower()


def _group_of(offer: Offer | None) -> str:
    """The group whose subscriptions replace each other; LEGACY_GROUP for one without an offer."""
    return offer.offer_group if offer else LEGACY_GROUP


def apply_event(provider_kind: str, event_id: str, events: list) -> bool:
    """Apply one provider event's neutral events. False if this event was applied before."""
    try:
        applied = db.session.execute(insert(PaymentEvent).values(provider_kind=provider_kind, event_id=event_id,
                                                                 received_at=utcnow())
                                     .on_conflict_do_nothing().returning(PaymentEvent.id)).first()
        if applied is None:
            db.session.rollback()
            return False
        to_cancel, touched, joined, to_stop, told = [], set(), [], [], []
        mismatched = False
        for event in events:
            if isinstance(event, Paid):
                mismatched = _paid(provider_kind, event, touched) or mismatched
            elif isinstance(event, Refunded):
                to_cancel += _refunded(provider_kind, event, touched, told)
            elif isinstance(event, SubscriptionStarted):
                unpaid = not any(isinstance(other, Paid) for other in events)
                to_cancel += _started(provider_kind, event, mismatched, touched, joined, unpaid)
            elif isinstance(event, SubscriptionEnded):
                _ended(provider_kind, event, touched)
            elif isinstance(event, Renewed):
                _renewed(provider_kind, event.reference, event.paid_through)
            elif isinstance(event, CustomerKnown):
                _customer_known(event)
            elif isinstance(event, RenewalResumed):
                to_stop += _resumed(provider_kind, event, touched)
        db.session.flush()
        for user in touched:
            refresh_donor(user)
            refresh_access(user)
            sync_tier_roles(user)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    for kind, reference in to_cancel:
        cancel_at_provider(kind, reference)
    for kind, reference in to_stop:
        stop_renewal_again(kind, reference)
    for outcome in told:
        tell(*outcome)
    for user in joined:
        _welcome(user)
    return True


def _paid(kind: str, event: Paid, touched: set) -> bool:
    """Record a payment. True if it does not match its offer, in which case it grants nothing."""
    user, offer = _row(User, event.user_id), _row(Offer, event.offer_id)
    matches = _matches(offer, event)
    now = utcnow()
    db.session.execute(insert(Payment).values(user_id=user.id if user else None, offer_id=offer.id if offer else None,
                                              provider_kind=kind, provider_reference=event.reference,
                                              amount_minor=event.amount_minor, currency=event.currency.lower(),
                                              status='paid' if matches else 'mismatch', created_at=now, settled_at=now)
                       .on_conflict_do_nothing())
    if not matches and offer is not None and event.currency.lower() == (offer.currency or '').lower():
        payment = Payment.query.filter_by(provider_kind=kind, provider_reference=event.reference).first()
        user_id = user.id if user else None
        if payment is not None and payment.status == 'mismatch' and \
                (settle(user_id, offer, event.amount_minor, payment.id)
                 or settle_credit(user_id, offer, event.amount_minor, payment.id)):
            payment.status = 'paid'
        # Paid already where another event about the same payment settled its reduced price first
        matches = payment is not None and payment.status == 'paid' and payment.amount_minor == event.amount_minor
    if user:
        touched.add(user)
    return not matches


def _refunded(kind: str, event: Refunded, touched: set, told: list) -> list:
    """Mark the payment refunded. Adapters send this for a whole refund only, so a subscription's payment also ends the
    subscription at once. Returns what the provider must cancel, as (kind, reference), even where it was already set to
    stop at a period end, which the member could turn back on. Organizer reward periods following it end too, and who to
    tell goes in `told`. Time the subscription had taken over from an earlier one is given back."""
    payment = Payment.query.filter_by(provider_kind=kind, provider_reference=event.reference).first()
    if payment is None:
        return []
    bought = _bought_with(payment)
    payment.status = 'refunded'
    payment.settled_at = utcnow()
    user = db.session.get(User, payment.user_id) if payment.user_id else None
    if user is None:
        return []
    touched.add(user)
    offer = _row(Offer, payment.offer_id)
    if offer is None or offer.kind != 'subscription':
        return []
    db.session.flush()
    source_refunded(user, payment)
    if bought is not None:
        _pull_back(bought, offer)
        if bought.status != 'active':
            told += _take_out(bought, offer)
    held = MemberSubscription.query.filter_by(user_id=user.id, offer_id=offer.id, provider_kind=kind, status='active') \
        .order_by((MemberSubscription.provider_reference == event.reference).desc(), MemberSubscription.id.desc()).first()
    if bought is not None and bought.current_period_end is not None and bought.status != 'active':
        held = None   # a prepaid period that a later one followed: that one has a payment of its own
    if held is None:
        return _end_unfounded(user, offer.offer_group)
    told += withdraw_rewards(held)
    end_now(held)
    _give_back(held)
    return [(kind, held.provider_reference), *_end_unfounded(user, offer.offer_group)]


def _bought_with(payment: Payment) -> MemberSubscription | None:
    """The subscription `payment` paid for, ended or not: a prepaid period by its reference, else the newest to its offer
    that had begun by then."""
    rows = MemberSubscription.query.filter_by(user_id=payment.user_id, offer_id=payment.offer_id,
                                              provider_kind=payment.provider_kind)
    return rows.filter_by(provider_reference=payment.provider_reference).first() or \
        rows.filter(MemberSubscription.created_at <= payment.created_at + SAME_CHECKOUT) \
        .order_by(MemberSubscription.id.desc()).first()


def _pull_back(refunded: MemberSubscription, offer: Offer) -> None:
    """Prepaid and free periods added after `refunded` was bought start when its time runs out. That time is no longer
    paid for, so they start and end that much sooner, each as long as before. Not one of a higher tier, which did not
    wait for it. Call it before `refunded` is ended, in the caller's transaction."""
    through = refunded.current_period_end or refunded.renews_at
    if through is None:
        return
    now, end = utcnow(), capped(refunded, through)
    begins = through - timedelta(days=PERIOD_DAYS.get(offer.interval, 0)) if refunded.current_period_end else now
    unused = end - max(now, begins)
    if unused <= timedelta(0):
        return
    for row, later in db.session.execute(
            db.select(MemberSubscription, Offer).join(Offer, MemberSubscription.offer_id == Offer.id)
            .where(MemberSubscription.user_id == refunded.user_id, Offer.offer_group == offer.offer_group,
                   MemberSubscription.id > refunded.id, MemberSubscription.current_period_end > end)).all():
        if higher(later, offer):
            continue
        row.current_period_end -= unused
        if row.ends_at is not None and row.ends_at > end:
            row.ends_at -= unused
    db.session.flush()


def _replaced(subscription: MemberSubscription) -> list[MemberSubscription]:
    """What `subscription` took over the unused time of, oldest first. Locked, so that a refund of one and a cancellation
    giving it back can't both have it."""
    db.session.flush()
    return MemberSubscription.query.filter_by(replaced_by_id=subscription.id).order_by(MemberSubscription.id) \
        .with_for_update(of=MemberSubscription).all()


def _take_out(refunded: MemberSubscription, offer: Offer) -> list:
    """`refunded` had been replaced already: what it had taken over passes to what replaced it, and it is not given back
    itself. Nor are the organizer reward periods that followed it and were replaced with it: their time goes too, as
    `withdraw_rewards` does for one still held. Returns who to tell. In the caller's transaction."""
    for row in _replaced(refunded):
        row.replaced_by_id = refunded.replaced_by_id
    later, refunded.replaced_by_id, told = refunded.replaced_by_id, None, []
    db.session.flush()
    rewards = MemberSubscription.query.filter(
        MemberSubscription.replaced_by_id == later, MemberSubscription.provider_kind == 'reward',
        MemberSubscription.id > refunded.id).order_by(MemberSubscription.id).all() if later is not None else []
    for reward in rewards:
        _pull_back(reward, offer)
        reward.replaced_by_id = None
        told.append((WITHDRAWN, reward.user_id, reward.id))
    db.session.flush()
    return told


def _give_back(ended: MemberSubscription) -> bool:
    """`ended` was refunded, or ended before its first charge: what it had taken over is held again for the time it still
    has, which was paid for or given on its own. One that renewed by itself was cancelled at its provider when it was
    replaced, so it runs out at the end of what was paid. True if there was any. Call it after `_pull_back`, in the
    caller's transaction."""
    now, given = utcnow(), False
    for row in _replaced(ended):
        row.replaced_by_id = None
        end = held_end(row)
        if end is None or end <= now:
            continue
        given = True
        row.status, row.ended_at = 'active', None
        if row.current_period_end is None:
            row.ends_at = end
        elif row.ends_at is None:
            row.cancelled_at = None   # set when it was replaced, not by a cancellation
    db.session.flush()
    return given


def _unused_due(cancelled: MemberSubscription) -> list[RefundDue]:
    """What is owed for the unused part of every period paid for that ends with `cancelled`: its own, and those it took
    over, and they in turn. What is owed for one of those is no longer held, so its end moves to the cancelled one: a
    refund of `cancelled` can't give that time back as well, nor a higher tier take it off its price. Each payment counts
    once: one plan bought twice within the hour has one payment that fits both. In the caller's transaction."""
    own = refund_due(cancelled, _row(Offer, cancelled.offer_id))
    dues = {own.payment_id: own} if own is not None else {}
    followed = _replaced(cancelled) if cancelled.ends_at is not None else []
    while followed:
        row = followed.pop(0)
        followed += _replaced(row)
        due = refund_due(row, _row(Offer, row.offer_id), since=cancelled.ends_at)
        if due is not None:
            row.ends_at = cancelled.ends_at
            dues.setdefault(due.payment_id, due)
    return by_currency(list(dues.values()))


def _waits_for_replaced(row: MemberSubscription) -> bool:
    """Whether the first charge of `row` waits for time still paid for that it took over."""
    ends = [end for end in map(held_end, _replaced(row)) if end is not None]
    return bool(ends) and row.renews_at <= max(ends) + SAME_CHECKOUT


def _end_unfounded(user: User, group: str) -> list:
    """After a refund: end the subscriptions in `group` not yet charged, whose first charge waits for the time that was
    refunded, and give back what they had taken over. Returns what the provider must cancel, as (kind, reference). In
    the caller's transaction."""
    ended = []
    for row, offer in held_in(user, group):
        if row.current_period_end is None and row.renews_at is not None and row.ends_at is None \
                and held_end(row) is None and waits_too_long(user, offer, row.renews_at) and not _waits_for_replaced(row):
            end_now(row)
            _give_back(row)
            ended.append((row.provider_kind, row.provider_reference))
    return ended


def _resumed(kind: str, event: RenewalResumed, touched: set) -> list:
    """A renewal the organizer reward stopped, turned back on by the member at the provider. While a reward period
    follows it, it is returned to be stopped again, as (kind, reference); with none, the member means to pay, and it
    renews again. One the reward did not stop is left as it is: a cancellation's end stands."""
    row = MemberSubscription.query.filter_by(provider_kind=kind, provider_reference=event.reference, status='active').first()
    if row is None or row.reward_stopped_at is None:
        return []
    if reward_follows(row):
        return [(kind, row.provider_reference)]
    row.ends_at = row.reward_stopped_at = None
    touched.add(db.session.get(User, row.user_id))
    return []


def _started(kind: str, event: SubscriptionStarted, mismatched: bool, touched: set, joined: list,
             unpaid: bool = False) -> list:
    """Record a subscription and end the others in its group: at once, or for a higher tier than the new one when what is
    paid for of it runs out, as nobody loses what they have. Returns what the provider must now cancel, as (kind, ref).
    One whose first payment did not match its offer is kept for the admin to see, and neither grants nor replaces; so is
    one `unpaid` whose first charge waits for time no longer held (waits_too_long), which is cancelled as well. One
    for an account that is gone is cancelled; its payment stays on the ledger, for the admin to refund. A subscription
    activates a pending account."""
    user, offer = _row(User, event.user_id), _row(Offer, event.offer_id)
    if user is None:
        return [(kind, event.reference)]
    stale = False
    if unpaid and offer is not None and event.renews_at is not None:
        # A cancellation holds its row's lock while it asks the provider: wait for it, and read what it left
        db.session.flush()
        MemberSubscription.query.filter_by(user_id=user.id, status='active').order_by(MemberSubscription.id) \
            .populate_existing().with_for_update(of=MemberSubscription).all()
        # A provider can report one start twice, even at once: the first report decided, so look only when it is done
        known = MemberSubscription.query.filter_by(provider_kind=kind, provider_reference=event.reference).first()
        stale = known.status == 'mismatch' if known else waits_too_long(user, offer, event.renews_at)
    if stale:
        current_app.logger.warning(f'Payments: {kind} subscription {event.reference} of account {user.id} would first be '
                                   'charged after the time it was to follow, which is no longer held; cancelled')
    mismatched = mismatched or stale
    db.session.execute(insert(MemberSubscription).values(user_id=user.id, offer_id=offer.id if offer else None,
                                                         provider_kind=kind, provider_reference=event.reference,
                                                         status='mismatch' if mismatched else 'active',
                                                         current_period_end=_prepaid_until(kind, user, offer),
                                                         created_at=utcnow())
                       .on_conflict_do_nothing())
    if event.renews_at is not None:
        _renewed(kind, event.reference, event.renews_at)
    touched.add(user)
    if mismatched:
        return [(kind, event.reference)] if stale else []
    if user.registration_pending_since is not None:
        user.registration_pending_since = None
        joined.append(user)
    replaced = []
    group, now = _group_of(offer), utcnow()
    if offer is not None:
        use_up_lower(user, offer, event.reference)
    started = MemberSubscription.query.filter_by(provider_reference=event.reference).one()
    for other in MemberSubscription.query.filter(MemberSubscription.user_id == user.id,
                                                 MemberSubscription.status == 'active',
                                                 MemberSubscription.provider_reference != event.reference):
        held = _row(Offer, other.offer_id)
        if _group_of(held) == group:
            end = held_end(other)
            has_time = end is not None and end > now
            if has_time and offer is not None and lower(offer, held):
                other.ends_at, other.cancelled_at = end, other.cancelled_at or now
            else:
                other.replaced_by_id = started.id if has_time else None
                other.status = 'ended'
                other.ended_at = other.cancelled_at = now
            replaced.append((other.provider_kind, other.provider_reference))
    return replaced


def _prepaid_until(kind: str, user: User, offer: Offer | None) -> datetime | None:
    """When a period paid for in advance runs out, or None for what recurs."""
    if not adapter_for(kind).prepaid or offer is None:
        return None
    return starts_after(user, offer) + timedelta(days=PERIOD_DAYS[offer.interval])


def remind_expiring_prepaid() -> int:
    """Tell members whose prepaid time runs out, which does not renew by itself: once a UTC day from REMINDER_DAYS
    before, however often the daily task runs. Not for a period another already held in its group follows: a reward
    period, a gift or one paid for early. Also for one whose renewal the organizer reward stopped (reward_stopped_at),
    to its cancelled end. A mail that fails is tried again on the next run."""
    now, sent = utcnow(), 0
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    due = MemberSubscription.query.filter(MemberSubscription.status == 'active',
                                          or_(MemberSubscription.reminded_at.is_(None),
                                              MemberSubscription.reminded_at < today),
                                          or_(and_(MemberSubscription.ends_at.is_(None),
                                                   MemberSubscription.current_period_end > now,
                                                   MemberSubscription.current_period_end <= now + timedelta(days=REMINDER_DAYS)),
                                              and_(MemberSubscription.reward_stopped_at.isnot(None),
                                                   MemberSubscription.current_period_end.is_(None),
                                                   MemberSubscription.ends_at > now,
                                                   MemberSubscription.ends_at <= now + timedelta(days=REMINDER_DAYS)))) \
        .order_by(MemberSubscription.id).all()
    for subscription in due:
        user = db.session.get(User, subscription.user_id)
        if user.deleted or not user.email:
            continue
        offer = _row(Offer, subscription.offer_id)
        ends = subscription.current_period_end or subscription.ends_at
        if offer is not None and held_until(user, offer.offer_group) > ends:
            continue
        days_left = (ends.date() - now.date()).days
        try:
            send_prepaid_reminder(user, offer.title if offer else '', ends, days_left)
        except Exception as error:
            current_app.logger.warning(f'prepaid reminder failed for account {user.id}: {type(error).__name__}')
            continue
        subscription.reminded_at = now
        sent += 1
    db.session.commit()
    return sent


def end_expired_prepaid() -> int:
    """What the daily task does. The same as a provider saying a subscription has ended."""
    now = utcnow()
    expired = MemberSubscription.query.filter(MemberSubscription.status == 'active',
                                              or_(MemberSubscription.current_period_end < now, MemberSubscription.ends_at < now)).all()
    for subscription in expired:
        subscription.status = 'ended'
        subscription.ended_at = utcnow()
    db.session.flush()
    for user in {db.session.get(User, subscription.user_id) for subscription in expired}:
        refresh_donor(user)
        refresh_access(user)
        sync_tier_roles(user)
    db.session.commit()
    # Cancelled at its provider too, in case a lost webhook hid that the member turned it back on: nothing goes on
    # charging for a membership that has ended
    for subscription in expired:
        if subscription.reward_stopped_at is not None and subscription.current_period_end is None:
            cancel_at_provider(subscription.provider_kind, subscription.provider_reference)
    return len(expired)


def _renewed(kind: str, reference: str, paid_through) -> None:
    """Move a subscription's renewal date forward, never back: webhooks arrive in any order. A prepaid one has its end
    in current_period_end, and one not yet known (its start can come after its first renewal) is left to its start."""
    subscription = MemberSubscription.query.filter_by(provider_kind=kind, provider_reference=reference).first()
    if subscription is None or subscription.current_period_end is not None:
        return
    if subscription.renews_at is None or paid_through > subscription.renews_at:
        subscription.renews_at = paid_through


def _ended(kind: str, event: SubscriptionEnded, touched: set) -> None:
    """The provider says a subscription is over. One cancelled here that is paid for until later is left to the daily
    task: some providers cancel at once. One replaced here has ended already, and keeps its dates in case its time is
    given back. What the one ending had taken over is given back, where it still has time. One its member cancelled at the provider counts as cancelled by them, unless it
    had already ended for want of payment, or the organizer reward is what stopped it renewing."""
    subscription = MemberSubscription.query.filter_by(provider_kind=kind, provider_reference=event.reference).first()
    if subscription is None or subscription.replaced_by_id is not None:
        return
    if subscription.ends_at is not None and subscription.ends_at > utcnow():
        return
    now = utcnow()
    if event.by_member and subscription.status != 'ended' and subscription.reward_stopped_at is None:
        subscription.cancelled_at = subscription.cancelled_at or now
    subscription.status, subscription.ended_at, subscription.ends_at = 'ended', now, None
    _give_back(subscription)
    touched.add(db.session.get(User, subscription.user_id))


def _customer_known(event: CustomerKnown) -> None:
    """Keep the member's customer id, by which later invoices are matched to them."""
    user = _row(User, event.user_id)
    if user:
        user.stripe_customer_id = event.customer


def _welcome(user: User) -> None:
    """The fee is paid. Mail failing leaves an account that can ask for it again at /auth/resend_email: the webhook
    has been applied, and a retry would do nothing."""
    if not checks_addresses(user.home_domain()):
        finalize_user_setup(user)
        return
    try:
        send_verification_email(user)
    except Exception as error:
        current_app.logger.warning(f'paid registration: no verification mail for account {user.id}: {type(error).__name__}')


def cancel_subscription(subscription: MemberSubscription) -> list[RefundDue]:
    """The member cancelling. The provider first, which stops charging at once: if it refuses, nothing here has changed
    and they are still paying. What they have paid for runs to the end of its month, or sooner if it runs out; the daily
    sweep ends it then. One not yet charged that had taken over time already held ends now, and gives that back. The
    unused part of a year, of what it followed, and of bitcoin months bought ahead is owed back pro rata: whoever
    handles payments is told the amount, in each currency it was paid in, which is returned for the member."""
    user = db.session.get(User, subscription.user_id)
    adapter_for(subscription.provider_kind).cancel(subscription.provider_reference)
    if held_end(subscription) is None and _give_back(subscription):
        end_now(subscription)
    else:
        end_at_month_end(subscription)
    subscription.cancelled_at = utcnow()
    drop_reserved(user)
    dues = _unused_due(subscription)
    for due in dues:
        tell_refund_due(user, subscription, due)
    db.session.flush()
    refresh_donor(user)
    refresh_access(user)
    sync_tier_roles(user)
    db.session.commit()
    return dues


def end_refunded(subscription: MemberSubscription) -> None:
    """An admin ending a paid plan they refunded in full where its provider does not tell us (a bitcoin refund, made
    outside its invoice). As for a refund the provider reports: its settled payment is marked refunded, the organizer
    reward periods following it end and the member is told, it ends now, what it had taken over is given back, and a
    provider that renews it is told to stop charging. The caller holds the row's lock."""
    user = db.session.get(User, subscription.user_id)
    payment = settled_payment(subscription)
    if payment is not None:
        payment.status, payment.settled_at = 'refunded', utcnow()
        db.session.flush()
        source_refunded(user, payment)
    told = withdraw_rewards(subscription)
    offer = _row(Offer, subscription.offer_id)
    if offer is not None:
        _pull_back(subscription, offer)
    end_now(subscription)
    _give_back(subscription)
    unfounded = _end_unfounded(user, offer.offer_group) if offer is not None else []
    db.session.flush()
    refresh_donor(user)
    refresh_access(user)
    sync_tier_roles(user)
    db.session.commit()
    for kind, reference in [(subscription.provider_kind, subscription.provider_reference), *unfounded]:
        cancel_at_provider(kind, reference)
    for outcome in told:
        tell(*outcome)


def _registration_group(user: User) -> str | None:
    """The offer group that pays for this account's domain, if its domain charges."""
    domain = domain_by_id(user.site_domain_id)
    if not paid_registration(domain):
        return None
    offer = db.session.get(Offer, domain.registration_offer_id)
    return offer.offer_group if offer else None


def refresh_access(user: User) -> None:
    """User.access_lapsed_at, from what the member holds in the group that pays for their domain. A plan change in the
    group never lapses, and somebody who has held no plan there never does: an account an admin made, or one from before
    the domain charged, has nothing to lapse from. Complimentary membership never lapses."""
    group = _registration_group(user)
    if group is None or complimentary_of(user) is not None:
        user.access_lapsed_at = None
        return
    held = [row for row in MemberSubscription.query.filter_by(user_id=user.id)
            if _group_of(_row(Offer, row.offer_id)) == group]
    if any(row.status == 'active' for row in held):
        user.access_lapsed_at = None
    elif any(row.status == 'ended' for row in held) and user.access_lapsed_at is None:
        user.access_lapsed_at = utcnow()


def end_subscriptions_of(user: User) -> None:
    """The account is being deleted: stop charging it, and let its ledger rows keep their amounts without it. The
    provider is told after the commit, with retries, and a provider that is down does not hold up the deletion."""
    subscriptions = active_subscriptions_of(user)
    for subscription in subscriptions:
        subscription.status = 'ended'
        subscription.ended_at = utcnow()
    Payment.query.filter_by(user_id=user.id).update({Payment.user_id: None})
    TierCredit.query.filter_by(user_id=user.id).delete()
    user.donor_until = None
    db.session.commit()
    for subscription in subscriptions:
        cancel_at_provider(subscription.provider_kind, subscription.provider_reference)


def active_subscriptions_of(user: User) -> list[MemberSubscription]:
    """What the member holds now, oldest first, one already cancelled but not yet ended included."""
    return MemberSubscription.query.filter_by(user_id=user.id, status='active').order_by(MemberSubscription.id).all()


def refresh_donor(user: User) -> None:
    """User.donor_until from what the member holds."""
    subscriptions = db.session.execute(
        db.select(Offer.grants_donor).select_from(MemberSubscription).outerjoin(Offer, MemberSubscription.offer_id == Offer.id)
        .where(MemberSubscription.user_id == user.id, MemberSubscription.status == 'active')).all()
    # no offer: migrated from the environment, where every plan granted it
    if any(grants is None or grants for grants, in subscriptions):
        user.donor_until = DONOR_WHILE_SUBSCRIBED
        return
    until = None
    payments = db.session.execute(
        db.select(Payment.created_at, Offer.donor_days).join(Offer, Payment.offer_id == Offer.id)
        .where(Payment.user_id == user.id, Payment.status == 'paid', Offer.kind == 'donation',
               Offer.grants_donor.is_(True))).all()
    for created_at, days in payments:
        ends = DONOR_WHILE_SUBSCRIBED if days is None else created_at + timedelta(days=days)
        until = ends if until is None or ends > until else until
    user.donor_until = until


def holds_offer(user: User, offer: Offer) -> bool:
    """What a later perk asks. A subscription is held while active, a one-off once paid and not refunded."""
    if offer.kind == 'subscription':
        return MemberSubscription.query.filter_by(user_id=user.id, offer_id=offer.id, status='active').first() is not None
    return Payment.query.filter_by(user_id=user.id, offer_id=offer.id, status='paid').first() is not None
