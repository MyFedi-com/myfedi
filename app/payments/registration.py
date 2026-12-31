"""A paid domain's first fee. The account is made pending and can't log in, and only a verified webhook activates it.

No mail goes out until the fee is paid, so an unpaid signup can't be used to send mail to a stranger. Somebody who
abandons the provider's page comes back by logging in: the right password leads to a new checkout, with no session.
Whoever doesn't pay is removed by `remove_unpaid_registrations`.
"""
from datetime import timedelta

from flask import current_app, redirect, url_for
from flask_babel import _

from app.extensions import celery, db
from app.models import User, utcnow
from app.onion import is_onion_request
from app.tables.payments import MemberSubscription, Offer, PromoCode, Referral
from app.payments.adapters import adapter_for
from app.payments.adapters.base import ProviderError
from app.payments.discounts import reserve, usable
from app.payments.screening import sanctions_refusal
from app.payments.signup_domain import account_domain, membership_tiers
from app.payments.summary import Lapsed, lapse_of, summarise
from app.payments.tasks import cancel_at_provider
from app.storefront import current_storefront, home_storefront
from app.usage_stats import mark_error_page
from app.utils import get_task_session, patch_db_session, render_template

UNPAID_ACCOUNT_HOURS = 48   # a checkout lasts less, so nobody can pay for an account that is gone


def registration_tiers() -> list[Offer]:
    """What signing up here may pay for, while it can be paid for: this domain's membership tiers, but one whose sign-up
    domain cannot take the account now. None while the domain's own is not among them."""
    here = current_storefront()
    tiers = [offer for offer in membership_tiers(here, is_onion_request()) if account_domain(offer, here) is not None]
    return tiers if any(offer.id == here.registration_offer_id for offer in tiers) else []


def joinable_tier_ids(site) -> frozenset[int]:
    """The offers a visitor here is asked to join for, not to log in for: the tiers, while registering is open."""
    if site is None or site.registration_mode == 'Closed':
        return frozenset()
    return frozenset(offer.id for offer in registration_tiers())


def registration_offer(chosen: int | None = None) -> Offer | None:
    """The tier `chosen`, if it is one here; else the domain's own. None where signing up can't be paid for."""
    tiers = registration_tiers()
    return next((offer for offer in tiers if offer.id == chosen), None) \
        or next((offer for offer in tiers if offer.id == current_storefront().registration_offer_id), None)


def _result_url(user: User, result: str) -> str:
    """Where the provider sends the browser back to: the account's home domain, where its bare name logs in. From an
    onion, back to the onion."""
    if is_onion_request():
        return url_for('payments.result', result=result, _external=True)
    with home_storefront(user):
        return url_for('payments.result', result=result, _external=True)


def registration_checkout(user: User):
    """To the provider's page, for a pending account, for the tier it chose. What registering and logging in both lead
    to. The code given at registering is reserved for this checkout; one that can no longer be used is explained, and
    the full price applies. A provider that is down is a 503 page, its reason only in the log. So is a tier that the
    account's home domain does not sell now, wherever they log in: another is never charged in its place."""
    offer = next((tier for tier in membership_tiers(user.home_domain(), is_onion_request())
                  if tier.id == user.pending_offer_id), None)
    if offer is None:
        current_app.logger.warning(f'Registration checkout: offer {user.pending_offer_id}, chosen by user {user.id}, '
                                   'is not sold on their domain')
        mark_error_page()
        return render_template('generic_message.html', title=_('Create new account'),
                               message=_('The tier you chose cannot be paid for at the moment, and nothing was charged. '
                                         'Log in as %(account)s within two days to try again. After that the account is '
                                         'removed, and you can register again with another tier.',
                                         account=user.lemmy_link())), 503
    try:
        code = db.session.get(PromoCode, user.pending_promo_code_id) if user.pending_promo_code_id else None
        discount = code if code is not None and usable(code) and reserve(user, code, offer) is not None else None
        lapsed = lapse_of(code, user, offer) or Lapsed(code.code, 'not_for_this', None) \
            if code is not None and discount is None else None
        if (refusal := sanctions_refusal(offer, user)) is not None:
            return refusal
        url = adapter_for(offer.provider_kind).checkout(
            offer, user, _result_url(user, 'success'), _result_url(user, 'failure'), discount=discount)
        by_referral = code is not None and Referral.query.filter_by(referred_id=user.id).first() is not None
        if lapsed is not None:
            user.pending_promo_code_id = None
            db.session.commit()
        return render_template('payments/summary.html', title=_('Before you pay'),
                               summary=summarise(offer, user, discount, url, lapsed, by_referral=by_referral),
                               pay_url=url, back_url=None, account=user.lemmy_link())
    except ProviderError as error:
        current_app.logger.warning(f'Registration checkout for offer {offer.id} ({offer.provider_kind}) by user '
                                   f'{user.id} failed: {error}')
        mark_error_page()
        return render_template('generic_message.html', title=_('Create new account'),
                               message=_('The payment provider is unavailable at the moment. Your account is saved: log in as '
                                         '%(account)s within two days to try again.', account=user.lemmy_link())), 503


@celery.task
def remove_unpaid_registrations() -> int:
    """Daily. An account that never paid has never logged in, so nothing refers to it but its own subscription row, kept
    if the first payment didn't match its offer. That one is cancelled, or the provider would go on charging for it."""
    session = get_task_session()
    try:
        with patch_db_session(session):
            unpaid = session.query(User).filter(
                User.registration_pending_since < utcnow() - timedelta(hours=UNPAID_ACCOUNT_HOURS)).all()
            to_cancel = [(row.provider_kind, row.provider_reference) for row in session.query(MemberSubscription).filter(
                MemberSubscription.user_id.in_([user.id for user in unpaid]), MemberSubscription.status != 'ended')]
            for user in unpaid:
                session.delete(user)
            session.commit()
            for kind, reference in to_cancel:
                cancel_at_provider(kind, reference)
            return len(unpaid)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
