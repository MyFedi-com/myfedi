"""Organizer referral reward.

Members of the offers an admin chooses get a larger referral-code quota, and the next billing interval free while enough
of the members they referred keep paying. Models, settings and holding only: it must not import app.referral, which
imports it.
"""
from sqlalchemy import and_, exists, func, or_

from app.extensions import db
from app.models import User, utcnow
from app.tables.payments import MemberSubscription, Offer, Payment, Referral
from app.payments.holding import SAME_CHECKOUT, _paid_for, capped
from app.utils import get_setting

OFFERS_SETTING = 'organizer_reward_offers'
THRESHOLD_SETTING = 'organizer_reward_threshold'
CODE_QUOTA_SETTING = 'organizer_reward_code_quota'
LIFETIME_CAP_SETTING = 'organizer_reward_lifetime_cap'
DEFAULT_THRESHOLD = 10
DEFAULT_CODE_QUOTA = 110
# The providers that take money. Gift, complimentary and reward periods never count; a provider added later counts only
# once it is named here.
PAYING_PROVIDERS = ('btcpay', 'stripe', 'paypal')
# What a reward period may follow: never complimentary membership, which pays nothing to discount.
REWARDED_PROVIDERS = PAYING_PROVIDERS + ('gift', 'reward')
COMPLIMENTARY = 'complimentary'


def _whole(value) -> int | None:
    """`value` as a whole number, if it is one (a stored setting may be anything)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def reward_offers() -> list[int]:
    """The qualifying offers: the stored ids that are subscription offers here now, in the stored order. One deleted,
    turned into another kind or never a number is left out (and dropped when the admin form is next saved).
    """
    stored = get_setting(OFFERS_SETTING, [])
    ids = [value for value in stored if _whole(value) is not None] if isinstance(stored, list) else []
    if not ids:
        return []
    found = set(db.session.execute(db.select(Offer.id).where(Offer.id.in_(ids), Offer.kind == 'subscription'))
                .scalars())
    return [value for value in ids if value in found]


def reward_on() -> bool:
    """Whether the admin has turned the reward on, by choosing at least one offer that still qualifies."""
    return bool(reward_offers())


def threshold() -> int:
    """How many paying referred members earn the free tier; at least 1."""
    value = _whole(get_setting(THRESHOLD_SETTING, None))
    return value if value is not None and value >= 1 else DEFAULT_THRESHOLD


def code_quota() -> int:
    """The organizer quota per code; at least 1."""
    value = _whole(get_setting(CODE_QUOTA_SETTING, None))
    return value if value is not None and value >= 1 else DEFAULT_CODE_QUOTA


def lifetime_cap() -> int:
    """The lifetime cap for a member who qualifies for the quota; 0 is unlimited. Until set, the code quota."""
    value = _whole(get_setting(LIFETIME_CAP_SETTING, None))
    return value if value is not None and value >= 0 else code_quota()


def qualifies_for_quota(user) -> bool:
    """Whether `user` holds an active subscription to a qualifying offer, of any provider."""
    offers = reward_offers()
    if user is None or not offers:
        return False
    return db.session.execute(db.select(MemberSubscription.id).where(
        MemberSubscription.user_id == user.id, MemberSubscription.status == 'active',
        MemberSubscription.offer_id.in_(offers))).first() is not None


def _paying_now(now):
    """A clause true of a `MemberSubscription` that is paid for now: of a paying provider, active, not past a cancelled
    end (`ends_at`, which a cancellation sets to its month's end; a whole refund ends the row at once), and either
    prepaid and before its end, or renewing (no end of its own) with a settled payment since it began. The renewing rule
    is `app.payments.holding._paid_for`'s, in SQL (a test pins the two together).
    """
    settled = exists().where(
        Payment.user_id == MemberSubscription.user_id,
        Payment.offer_id.is_not_distinct_from(MemberSubscription.offer_id),
        Payment.provider_kind == MemberSubscription.provider_kind, Payment.status == 'paid',
        Payment.created_at >= MemberSubscription.created_at - SAME_CHECKOUT)
    return and_(
        MemberSubscription.status == 'active', MemberSubscription.provider_kind.in_(PAYING_PROVIDERS),
        or_(MemberSubscription.ends_at.is_(None), MemberSubscription.ends_at > now),
        or_(MemberSubscription.current_period_end > now,
            and_(MemberSubscription.current_period_end.is_(None), settled)))


def paying_referrals_by(referrer_ids: list[int]) -> dict[int, int]:
    """For each referrer, how many distinct members they referred (through any code they have had) are paying now and
    not banned or deleted. One query; a referrer with none is 0.
    """
    if not referrer_ids:
        return {}
    now = utcnow()
    paying = exists().where(MemberSubscription.user_id == Referral.referred_id, _paying_now(now))
    rows = db.session.execute(
        db.select(Referral.referrer_id, func.count(func.distinct(Referral.referred_id)))
        .join(User, User.id == Referral.referred_id)
        .where(Referral.referrer_id.in_(referrer_ids), User.banned.is_not(True), User.deleted.is_not(True), paying)
        .group_by(Referral.referrer_id)).all()
    counts = dict.fromkeys(referrer_ids, 0)
    counts.update({referrer_id: count for referrer_id, count in rows})
    return counts


def paying_referrals(user) -> int:
    """How many of the members `user` referred are paying now."""
    if user is None:
        return 0
    return paying_referrals_by([user.id])[user.id]


def _held_end(row: MemberSubscription):
    """When the time this row holds runs out, as `held_until` counts it: a prepaid end, or a renewing one's paid-through
    date once a payment for it has settled, and never past a cancelled end (`ends_at`, which a cancellation sets to its
    month's end, and at which the sweep ends it). None for one that holds nothing yet (a deferred first charge).
    """
    if row.current_period_end is not None:
        return capped(row, row.current_period_end)
    moments = [moment for moment in (row.renews_at, row.ends_at) if moment is not None]   # held_until's rule exactly
    if not moments or not _paid_for(row):
        return None
    return capped(row, max(moments))


def rewarded_subscription(user) -> MemberSubscription | None:
    """The subscription a reward period would follow: of the member's active ones to a qualifying offer, of a paying
    provider, a gift or a reward that holds time now, the one whose held time runs out last, the newest on a tie. Its
    offer, held now, is what the next period is of. None with the reward off, with none held, when the member holds
    complimentary membership in its group, who pays nothing to discount, or when something else in its group runs out
    later: they have moved to a tier that does not qualify.
    """
    offers = reward_offers()
    if user is None or not offers:
        return None
    rows = db.session.execute(
        db.select(MemberSubscription, Offer.offer_group).join(Offer, MemberSubscription.offer_id == Offer.id)
        .where(MemberSubscription.user_id == user.id, MemberSubscription.status == 'active')).all()
    now = utcnow()
    # Never a deferred first charge not yet paid, nor a period past its end that the sweep has yet to end
    candidates = [(end, row.id, row, group) for row, group in rows
                  if row.offer_id in offers and row.provider_kind in REWARDED_PROVIDERS
                  for end in (_held_end(row),) if end is not None and end > now]
    if not candidates:
        return None
    end, _id, row, group = max(candidates, key=lambda candidate: candidate[:2])
    if any(other.provider_kind == COMPLIMENTARY and other_group == group for other, other_group in rows):
        return None
    if any(other_group == group and (_held_end(other) or end) > end for other, other_group in rows):
        return None
    return row


def qualifies_for_reward(user) -> bool:
    """Whether a reward period is due to `user` when what they hold runs out: a rewarded subscription, not banned or
    deleted, and at least the threshold of paying referred members. A banned member keeps what was given.
    """
    if user is None or user.banned or user.deleted:
        return False
    return rewarded_subscription(user) is not None and paying_referrals(user) >= threshold()


def free_until_by(user_ids) -> dict[int, object]:
    """When each member's reward periods run out, for those who hold one now, in one query."""
    ids = list(user_ids)
    if not ids:
        return {}
    return dict(db.session.execute(
        db.select(MemberSubscription.user_id, func.max(MemberSubscription.current_period_end))
        .where(MemberSubscription.user_id.in_(ids), MemberSubscription.provider_kind == 'reward',
               MemberSubscription.status == 'active', MemberSubscription.current_period_end > utcnow())
        .group_by(MemberSubscription.user_id)).all())


def free_until(user):
    """When `user`'s reward periods run out, or None if they hold none now."""
    return free_until_by([user.id]).get(user.id) if user is not None else None
