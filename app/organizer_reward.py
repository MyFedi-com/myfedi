"""Organizer referral reward (spec docs/superpowers/specs/2026-12-17-organizer-referral-reward-design.md, OR1-OR12).

Members of the offers an admin chooses get a larger referral-code quota (OR2, OR8), and, from phase 2, the next billing
interval free while enough of the members they referred keep paying (OR3). Models, settings and holding only: it must
not import app.referral, which imports it."""
from sqlalchemy import and_, exists, func, or_

from app import db
from app.models import MemberSubscription, Offer, Payment, Referral, User, utcnow
from app.payments.holding import SAME_CHECKOUT
from app.utils import get_setting

OFFERS_SETTING = 'organizer_reward_offers'
THRESHOLD_SETTING = 'organizer_reward_threshold'
CODE_QUOTA_SETTING = 'organizer_reward_code_quota'
LIFETIME_CAP_SETTING = 'organizer_reward_lifetime_cap'
DEFAULT_THRESHOLD = 10
DEFAULT_CODE_QUOTA = 110
# The providers that take money (OR4). Gift, complimentary and reward periods never count; a provider added later counts
# only once it is named here.
PAYING_PROVIDERS = ('btcpay', 'stripe', 'paypal')


def _whole(value) -> int | None:
    """`value` as a whole number, if it is one (a stored setting may be anything)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def reward_offers() -> list[int]:
    """The qualifying offers (OR1): the stored ids that are subscription offers here now, in the stored order. One
    deleted, turned into another kind or never a number is left out (and dropped when the admin form is next saved)."""
    stored = get_setting(OFFERS_SETTING, [])
    ids = [value for value in stored if _whole(value) is not None] if isinstance(stored, list) else []
    if not ids:
        return []
    found = set(db.session.execute(db.select(Offer.id).where(Offer.id.in_(ids), Offer.kind == 'subscription'))
                .scalars())
    return [value for value in ids if value in found]


def reward_on() -> bool:
    return bool(reward_offers())


def threshold() -> int:
    """How many paying referred members earn the free tier (OR3); at least 1."""
    value = _whole(get_setting(THRESHOLD_SETTING, None))
    return value if value is not None and value >= 1 else DEFAULT_THRESHOLD


def code_quota() -> int:
    """The organizer quota per code (OR2); at least 1."""
    value = _whole(get_setting(CODE_QUOTA_SETTING, None))
    return value if value is not None and value >= 1 else DEFAULT_CODE_QUOTA


def lifetime_cap() -> int:
    """The lifetime cap for a member who qualifies for the quota (OR8); 0 is unlimited. Until set, the code quota."""
    value = _whole(get_setting(LIFETIME_CAP_SETTING, None))
    return value if value is not None and value >= 0 else code_quota()


def qualifies_for_quota(user) -> bool:
    """Whether `user` holds an active subscription to a qualifying offer, of any provider (D1)."""
    offers = reward_offers()
    if user is None or not offers:
        return False
    return db.session.execute(db.select(MemberSubscription.id).where(
        MemberSubscription.user_id == user.id, MemberSubscription.status == 'active',
        MemberSubscription.offer_id.in_(offers))).first() is not None


def _paying_now(now):
    """A clause true of a `MemberSubscription` that is paid for now (D2, OR4): of a paying provider, active, not past a
    cancelled end (`ends_at`, which a refund sets to its month's end, payments B6), and either prepaid and before its
    end, or renewing (no end of its own) with a settled payment since it began. The renewing rule is
    `app.payments.holding._paid_for`'s, in SQL (a test pins the two together)."""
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
    """For each referrer, how many distinct members they referred (through any code they have had, OR5) are paying now
    and not banned or deleted (D2). One query; a referrer with none is 0."""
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
    """How many of the members `user` referred are paying now (D2)."""
    if user is None:
        return 0
    return paying_referrals_by([user.id])[user.id]
