"""Organizer reward periods (spec 2026-12-17-organizer-referral-reward-design.md D4, OR3, OR6, OR7, OR9, OR12, OR13): the
daily run decides, for each member whose held time runs out within REMINDER_DAYS, whether a free period follows.

A member who qualifies has every renewing subscription in the group that would charge again stopped at its period end
first, so nothing is charged for time the reward covers; then a reward period of the offer they hold is added, starting
when what they hold runs out (PM8). A provider that refuses leaves nothing added, and the next run tries again. A member
who does not qualify gets nothing, and if what runs out is a reward period, is told once. Each member is decided under
their row's lock and committed on their own, so one failure leaves the rest done."""
import uuid
from datetime import timedelta

from flask import current_app
from flask_babel import _, force_locale

from app import db
from app.constants import NOTIF_DEFAULT
from app.email import send_organizer_reward_email
from app.models import MemberSubscription, Notification, Offer, User, utcnow
from app.organizer_reward import (REWARDED_PROVIDERS, paying_referrals, paying_referrals_by, reward_offers,
                                  rewarded_subscription, threshold)
from app.payments.adapters import adapter_for
from app.payments.adapters.base import ProviderError
from app.payments.core import REMINDER_DAYS, period_days, refresh_access, refresh_donor
from app.payments.holding import held_until
from app.tier_roles import sync_tier_roles
from app.utils import get_recipient_language

GRANTED, NOT_RENEWED = 'granted', 'not_renewed'
SUBTYPES = {GRANTED: 'organizer_reward_granted', NOT_RENEWED: 'organizer_reward_ended'}
SUBSCRIPTION_PAGE = '/user/settings/subscription'

__all__ = ['GRANTED', 'NOT_RENEWED', 'decide_rewards', 'paying_referrals']   # paying_referrals: patched in tests


def decide_rewards() -> list[tuple[str, int, int]]:
    """What the daily run does first. Who was told what, as (GRANTED or NOT_RENEWED, user id, subscription id): the
    reward period added, or the one that will not be followed."""
    offers = reward_offers()
    if not offers:
        return []
    user_ids = sorted(set(db.session.execute(
        db.select(MemberSubscription.user_id).where(MemberSubscription.status == 'active',
                                                    MemberSubscription.offer_id.in_(offers),
                                                    MemberSubscription.provider_kind.in_(REWARDED_PROVIDERS))).scalars()))
    counts = paying_referrals_by(user_ids)
    db.session.commit()
    told = []
    for user_id in user_ids:
        try:
            outcome = _decide(user_id, counts.get(user_id, 0))
        except Exception as error:   # one member's failure leaves the others decided
            db.session.rollback()
            current_app.logger.error(f'organizer reward: account {user_id} not decided: {type(error).__name__}')
            continue
        if outcome is not None:
            told.append(outcome)
    for outcome in told:
        _tell(*outcome)
    return told


def _tell(event: str, user_id: int, subscription_id: int) -> None:
    """A notification and an email, in the member's language (OR10). The period stands whatever happens here; a mail that
    fails is logged and not sent again: the notification is the record."""
    user = db.session.get(User, user_id)
    row = db.session.get(MemberSubscription, subscription_id)
    offer = db.session.get(Offer, row.offer_id)
    until, needed = row.current_period_end, threshold()
    with force_locale(get_recipient_language(user.id)):
        date = until.strftime('%Y-%m-%d')
        title = _('Your membership is free until %(date)s, because %(num)d of the members you referred are paying.',
                  date=date, num=needed) if event == GRANTED else \
            _('Fewer than %(num)d of the members you referred are paying, so your membership is no longer free after '
              '%(date)s.', date=date, num=needed)
        # author_id is the recipient, as for the delivery alerts: the API's schema requires an author
        db.session.add(Notification(title=title[:150], url=SUBSCRIPTION_PAGE, user_id=user.id, author_id=user.id,
                                    notif_type=NOTIF_DEFAULT, subtype=SUBTYPES[event], targets={'gen': '0'}))
        user.unread_notifications = (user.unread_notifications or 0) + 1
        db.session.commit()
        if not user.email:
            return
        try:
            send_organizer_reward_email(user, event, offer.title, until, needed)
        except Exception as error:
            current_app.logger.error(f'organizer reward: no mail for account {user.id}: {type(error).__name__}')


def _decide(user_id: int, count: int) -> tuple[str, int, int] | None:
    user = User.query.filter_by(id=user_id).with_for_update(of=User).first()   # of: User eager-loads outer joins
    row = rewarded_subscription(user)
    if row is None:
        db.session.commit()
        return None
    offer = db.session.get(Offer, row.offer_id)
    now = utcnow()
    if held_until(user, offer.offer_group) > now + timedelta(days=REMINDER_DAYS):
        db.session.commit()
        return None
    if user.banned or user.deleted or count < threshold():
        return _not_renewed(row, now)
    if not _stop_renewals(user, offer.offer_group):
        return None
    # Stopping commits, which let the lock go: another run may have granted since. Lock again and look again before
    # adding anything (security review 2026-12-17)
    user = User.query.filter_by(id=user_id).with_for_update(of=User).first()
    if rewarded_subscription(user) is None or \
            held_until(user, offer.offer_group) > utcnow() + timedelta(days=REMINDER_DAYS):
        db.session.commit()
        return None
    reward = MemberSubscription(user_id=user.id, offer_id=offer.id, provider_kind='reward',
                                provider_reference=f'reward:{uuid.uuid4().hex}', status='active', created_at=now,
                                current_period_end=held_until(user, offer.offer_group)
                                + timedelta(days=period_days(offer, 1)))
    db.session.add(reward)
    db.session.flush()
    refresh_donor(user)
    refresh_access(user)
    sync_tier_roles(user)
    db.session.commit()
    return GRANTED, user.id, reward.id


def _not_renewed(row: MemberSubscription, now) -> tuple[str, int, int] | None:
    """Nothing follows. A reward period running out is told once (OR10), which is also the day's renewal reminder."""
    if row.provider_kind != 'reward' or row.renewal_noticed_at is not None:
        db.session.commit()
        return None
    row.renewal_noticed_at = row.reminded_at = now
    db.session.commit()
    return NOT_RENEWED, row.user_id, row.id


def _stop_renewals(user: User, group: str) -> bool:
    """Stop, at its period end, every subscription in `group` that would charge again: active, renewing by itself (its
    adapter is not prepaid) and not already cancelled. A deferred first charge too. Each one stopped is recorded at
    once, as the provider now has it. False if a provider refused: the next run tries again."""
    renewing = db.session.execute(
        db.select(MemberSubscription).join(Offer, MemberSubscription.offer_id == Offer.id)
        .where(MemberSubscription.user_id == user.id, MemberSubscription.status == 'active',
               MemberSubscription.ends_at.is_(None), Offer.offer_group == group)
        .order_by(MemberSubscription.id)).scalars().all()
    for subscription in renewing:
        adapter = adapter_for(subscription.provider_kind)
        if adapter is None or getattr(adapter, 'prepaid', False):
            continue
        try:
            subscription.ends_at = adapter.cancel_at_period_end(subscription.provider_reference)
        except ProviderError as error:
            db.session.commit()   # what was stopped before it stays recorded
            current_app.logger.error(f'organizer reward: account {user.id}: {subscription.provider_kind} would not stop '
                                     f'renewing; tried again tomorrow ({type(error).__name__})')
            return False
        db.session.commit()
    return True
