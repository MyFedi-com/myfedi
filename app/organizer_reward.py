"""Organizer referral reward (spec docs/superpowers/specs/2026-12-17-organizer-referral-reward-design.md, OR1-OR12).

Members of the offers an admin chooses get a larger referral-code quota (OR2, OR8), and, from phase 2, the next billing
interval free while enough of the members they referred keep paying (OR3). Models, settings and holding only: it must
not import app.referral, which imports it."""
from app import db
from app.models import MemberSubscription, Offer
from app.utils import get_setting

OFFERS_SETTING = 'organizer_reward_offers'
THRESHOLD_SETTING = 'organizer_reward_threshold'
CODE_QUOTA_SETTING = 'organizer_reward_code_quota'
LIFETIME_CAP_SETTING = 'organizer_reward_lifetime_cap'
DEFAULT_THRESHOLD = 10
DEFAULT_CODE_QUOTA = 110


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
