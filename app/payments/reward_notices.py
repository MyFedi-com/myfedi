"""Organizer reward periods, told and followed up (spec 2026-12-17-organizer-referral-reward-design.md D4, OR10; code
review 2026-12-17): telling the member, whether a reward period follows a subscription, stopping again a renewal the
member turned back on, and ending the reward periods a refund leaves unpaid for. Apart from `rewards`, which imports
`core`, so that `core` and `tasks` may import this at the top."""
from flask import current_app
from flask_babel import _, force_locale

from app.extensions import db
from app.constants import NOTIF_DEFAULT
from app.email import send_organizer_reward_email
from app.models import Notification, User, utcnow
from app.tables.payments import MemberSubscription, Offer
from app.organizer_reward import threshold
from app.payments.adapters import adapter_for
from app.utils import get_recipient_language

GRANTED, NOT_RENEWED, RESTOPPED, WITHDRAWN = 'granted', 'not_renewed', 'restopped', 'withdrawn'
SUBTYPES = {GRANTED: 'organizer_reward_granted', NOT_RENEWED: 'organizer_reward_ended',
            RESTOPPED: 'organizer_reward_restopped', WITHDRAWN: 'organizer_reward_withdrawn'}
MAILED = (GRANTED, NOT_RENEWED)   # the others are told by notification alone
SUBSCRIPTION_PAGE = '/user/settings/subscription'


def tell(event: str, user_id: int, subscription_id: int) -> None:
    """Tell the member, in their language (OR10): a notification, and for GRANTED and NOT_RENEWED an email. What was
    decided stands whatever happens here: a failure is logged and not tried again, and leaves the next member's telling
    to go ahead (code review 2026-12-17)."""
    try:
        _tell(event, user_id, subscription_id)
    except Exception as error:
        db.session.rollback()
        current_app.logger.error(f'organizer reward: account {user_id} not told ({event}): {type(error).__name__}')


def _title(event: str, date: str, needed: int, plan: str) -> str:
    if event == GRANTED:
        return _('Your membership is free until %(date)s, because %(num)d of the members you referred are paying.',
                 date=date, num=needed)
    if event == NOT_RENEWED:
        return _('Fewer than %(num)d of the members you referred are paying, so your membership is not free after '
                 '%(date)s.', date=date, num=needed)
    if event == RESTOPPED:
        return _('Your subscription was set to renew again, but your referral reward makes it free until %(date)s, so '
                 'its renewal was stopped again and nothing is charged for that time.', date=date)
    return _('Your free period of %(plan)s from the referral reward was withdrawn, because the payment it followed was '
             'refunded.', plan=plan)


def _tell(event: str, user_id: int, subscription_id: int) -> None:
    user = db.session.get(User, user_id)
    row = db.session.get(MemberSubscription, subscription_id)
    offer = db.session.get(Offer, row.offer_id)
    until, needed = row.current_period_end or row.ends_at, threshold()   # a renewal stopped: its cancelled end
    with force_locale(get_recipient_language(user.id)):
        date = until.strftime('%Y-%m-%d')
        title = _title(event, date, needed, offer.title)
        # author_id is the recipient, as for the delivery alerts: the API's schema requires an author
        db.session.add(Notification(title=title[:150], url=SUBSCRIPTION_PAGE, user_id=user.id, author_id=user.id,
                                    notif_type=NOTIF_DEFAULT, subtype=SUBTYPES[event], targets={'gen': '0'}))
        user.unread_notifications = (user.unread_notifications or 0) + 1
        db.session.commit()
        if event not in MAILED or not user.email:
            return
        try:
            send_organizer_reward_email(user, event, offer.title, until, needed)
        except Exception as error:
            current_app.logger.error(f'organizer reward: no mail for account {user.id}: {type(error).__name__}')


def _following(user_id: int, group: str):
    """The member's active reward periods in `group`."""
    return db.session.execute(
        db.select(MemberSubscription).join(Offer, MemberSubscription.offer_id == Offer.id)
        .where(MemberSubscription.user_id == user_id, MemberSubscription.provider_kind == 'reward',
               MemberSubscription.status == 'active', Offer.offer_group == group)
        .order_by(MemberSubscription.current_period_end.desc(), MemberSubscription.id.desc())).scalars().all()


def reward_follows(row: MemberSubscription) -> bool:
    """Whether a reward period follows `row` in its group."""
    offer = db.session.get(Offer, row.offer_id) if row.offer_id is not None else None
    return offer is not None and bool(_following(row.user_id, offer.offer_group))


def stop_again(kind: str, reference: str) -> None:
    """A renewal the reward stopped, which the member turned back on at the provider (Stripe's billing portal), while a
    reward period follows: stopped again, so nothing is charged for time the reward covers, and the member told why
    (code review 2026-12-17). A ProviderError is the caller's to retry."""
    row = MemberSubscription.query.filter_by(provider_kind=kind, provider_reference=reference, status='active').first()
    if row is None or row.reward_stopped_at is None or not reward_follows(row):
        db.session.commit()
        return
    row.ends_at = adapter_for(kind).cancel_at_period_end(reference)
    row.reward_stopped_at = utcnow()
    reward = _following(row.user_id, db.session.get(Offer, row.offer_id).offer_group)[0]
    db.session.commit()
    tell(RESTOPPED, row.user_id, reward.id)


def withdraw_rewards(row: MemberSubscription) -> list[tuple[str, int, int]]:
    """A refund ended `row` (at once, refund policy 2026-12-18): the reward periods following it in its group end now too, as the period they followed
    is no longer paid for (code review 2026-12-17). In the caller's transaction; who to tell, once it is committed."""
    offer = db.session.get(Offer, row.offer_id) if row.offer_id is not None else None
    if offer is None:
        return []
    now, ended = utcnow(), []
    for reward in _following(row.user_id, offer.offer_group):
        reward.status, reward.ended_at = 'ended', now
        ended.append((WITHDRAWN, reward.user_id, reward.id))
    return ended
