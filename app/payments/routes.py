"""Provider webhooks, the donation page, the Subscription settings page, and what their forms post to: paying, stopping
paying, codes.

A browser coming back from a provider grants nothing: a payment counts only from a verified webhook.
"""
from flask import abort, current_app, flash, g, redirect, request, session, url_for
from babel.numbers import get_currency_name
from flask_babel import _, get_locale
from flask_login import current_user
from flask_wtf import FlaskForm

from app.extensions import db, limiter
from app.domain_status import own_setup
from app.member_site_states import own_site
from app.cms import plans_page_url
from app.complimentary import KIND as COMPLIMENTARY, complimentary_of
from app.models import utcnow
from app.tables.payments import MemberSubscription, Offer, Payment
from app.onion import clearnet_only, is_onion_request
from app.payments import bp
from app.payments.adapters import adapter_for
from app.payments.adapters.base import InvalidWebhook, ProviderError
from app.payments.screening import sanctions_refusal
from app.payments.core import active_subscriptions_of, apply_event, cancel_subscription
from app.payments.credits import reserve_credit
from app.payments.discounts import HELD_CODE, find_discount_code, reserve
from app.payments.forms import RedeemCodeForm
from app.payments.gifts import checking_codes, find_gift_code, goes_back_to, start_gift
from app.payments.holding import held_until
from app.payments.summary import Lapsed, held_code_row, lapse_of, summarise
from app.payments.offers import LINK, is_tier, membership_groups, money, offers_here
from app.payments.registration import joinable_tier_ids
from app.storefront import current_storefront, paid_registration
from app.usage_stats import mark_error_page
from app.utils import get_setting, login_required, login_required_if_private_instance, render_template, \
    safe_redirect_target

HISTORY_ROWS = 100
NOT_CANCELLED = ('gift', COMPLIMENTARY, 'reward')


@bp.route('/payments/webhook/<kind>', methods=['POST'])
def payment_webhook(kind):
    """Where every provider sends its events. The adapter checks that the event is genuine before anything is applied. A
    503 when reading it needed the provider and it could not be asked: the provider then sends it again."""
    adapter = adapter_for(kind)
    if adapter is None or not adapter.available():
        abort(404)
    try:
        event_id, events = adapter.parse_webhook(request.get_data(), request.headers)
    except InvalidWebhook:
        return 'invalid webhook', 400
    except ProviderError:
        return 'try again', 503
    apply_event(kind, event_id, events)
    return 'ok'


@bp.route('/stripe_webhook', methods=['POST'])
def stripe_webhook():
    """What Stripe's dashboard has configured on every existing site."""
    return payment_webhook('stripe')


@bp.route('/donations')
@login_required_if_private_instance
@limiter.limit('100 per 10 minutes')   # session first on the onion: a checkout POST can't be sent round
def donations():
    """Upstream's donation page: the donations on offer here and a donor's regular donations, to give or to stop.
    Membership is on the membership page ([membership]). Not /donate, a CMS page an admin may delete, while a donor must
    still be able to cancel. An offer already held is left out, as choosing it would start a second and cancel the
    first; a prepaid one stays, since paying again renews it. On the onion only prepaid subscriptions are shown, as
    nothing there manages the rest. With nothing to offer it says so on the page itself, as a 404: a logged-out visitor
    has no session cookie to carry a flash."""
    groups = membership_groups()
    offers = [offer for offer in offers_here() if not is_tier(offer, groups)]
    onion = is_onion_request()
    member = current_user.is_authenticated and not onion
    subscriptions = [row for row in active_subscriptions_of(current_user)
                     if row.provider_kind not in NOT_CANCELLED and not is_tier(_offer(row.offer_id), groups)
                     and (not onion or row.current_period_end)] if current_user.is_authenticated else []
    if not offers and not subscriptions:
        mark_error_page()
        return render_template('generic_message.html', title=_('Donation plans'),
                               message=_('Donation plans are not available on this site.')), 404
    prepaid = {offer.id for offer in offers if offer.provider_kind != LINK and adapter_for(offer.provider_kind).prepaid}
    held = {subscription.offer_id for subscription in subscriptions} - prepaid
    complimentary = complimentary_of(current_user) is not None
    plans = [] if complimentary else [offer for offer in offers if offer.id not in held]
    currency = get_setting('payment_currency') or next((offer.currency for offer in offers if offer.currency), None)
    return render_template('user/choose_plan.html', title=_('Choose a donation plan'), plans=plans,
                           subscriptions=subscriptions, titles={offer.id: offer.title for offer in Offer.query.all()},
                           member=member, prepaid=prepaid, complimentary=complimentary,
                           currency_name=get_currency_name(currency.upper(), count=2, locale=str(get_locale() or 'en'))
                           if currency else None)


@bp.route('/user/settings/subscription')
@login_required
def subscription():
    """Settings -> Subscription: the member's membership (tiers, a gift, complimentary membership; regular donations are
    /donations'), cancelling, a held code, the code box and their payments. Where a lapsed member is sent, so the login
    gate lets them in. Cancelling, the card and the payments stay off the onion."""
    onion = is_onion_request()
    member = not onion
    groups = membership_groups()
    offers = {offer.id: offer for offer in Offer.query.all()}
    subscriptions = [row for row in active_subscriptions_of(current_user)
                     if (row.provider_kind in NOT_CANCELLED or is_tier(offers.get(row.offer_id), groups))
                     and (not onion or row.current_period_end or row.provider_kind == COMPLIMENTARY)]
    complimentary = complimentary_of(current_user) is not None
    payments = Payment.query.filter_by(user_id=current_user.id).order_by(Payment.created_at.desc()) \
        .limit(HISTORY_ROWS).all() if member else []
    return render_template('user/subscription.html', title=_('Subscription'), here=request.path, member=member,
                           subscriptions=subscriptions, titles={offer_id: offer.title for offer_id, offer in offers.items()},
                           payments=payments, complimentary=complimentary,
                           own_site=own_site(current_user), site_setup=own_setup(current_user),
                           lapsed=current_user.access_has_lapsed(),
                           plans_url=plans_page_url(), redeem_form=None if complimentary else RedeemCodeForm(),
                           held_code=None if complimentary else find_discount_code(session.get(HELD_CODE)),
                           currency=get_setting('payment_currency'))


def _offer(offer_id: int | None) -> Offer | None:
    """The offer a subscription names, or None."""
    return db.session.get(Offer, offer_id) if offer_id else None


def _back():
    """Back to the page a member's form was on (the membership page), or /donations."""
    return redirect(safe_redirect_target(request.form.get('next'), url_for('payments.donations')))


@bp.route('/donations/redeem', methods=['POST'])
@login_required
def redeem():
    """A member adds a gift code's free period. A member's referral code is for joining, so it is not found here
    (find_gift_code)."""
    form = RedeemCodeForm()
    if complimentary_of(current_user) is not None:
        return _complimentary()
    if form.validate_on_submit():
        with checking_codes():   # guessing is slowed by a bucket every code form shares
            gift = find_gift_code(form.code.data)
            discount = find_discount_code(form.code.data) if gift is None else None
        subscription = start_gift(current_user, gift) if gift is not None else None
        if subscription is not None:
            until, after = subscription.current_period_end.strftime('%Y-%m-%d'), goes_back_to(current_user, subscription)
            flash(_('Thank you. Your subscription now runs until %(date)s.', date=until) if after is None else
                  _('Thank you. You have %(offer)s until %(date)s. After that you go back to %(held)s.',
                    offer=_offer(subscription.offer_id).title, date=until, held=after.title))
        elif discount is not None:
            session[HELD_CODE] = discount.code
            flash(_('Code %(code)s will be taken off your next payment.', code=discount.code))
        else:
            db.session.rollback()   # lets go of the code's row lock
            flash(_('That code cannot be used.'), 'error')
    return _back()


@bp.route('/donations/code/clear', methods=['POST'])
@login_required
def clear_code():
    """Forget a held discount code. The site's CSRF protection turns away a POST without its token before this runs."""
    session.pop(HELD_CODE, None)
    return _back()


@bp.route('/donations/checkout/<int:offer_id>', methods=['POST'])
@login_required_if_private_instance
@limiter.limit('20 per 10 minutes')
def checkout(offer_id):
    """A one-off needs no account. A guest has no session to bind a CSRF token to, and a forged request acts for nobody
    and only makes an unpaid session at the provider, so the limit above is what guards this for them."""
    offer = next((offer for offer in offers_here() if offer.id == offer_id and offer.kind != LINK), None)
    if offer is None:
        abort(404)
    if current_user.is_anonymous and offer.kind == 'donation':
        url, refusal = _provider_url(offer, None)
        return refusal or _summary_page(offer, None, None, url)
    if complimentary_of(current_user) is not None:
        return _complimentary()
    return _member_checkout(offer)


def _complimentary():
    """Somebody holding complimentary membership is not asked to pay, and their payment is not taken."""
    flash(_('Your membership is complimentary: there is nothing to pay.'))
    return _back()


@login_required
def _member_checkout(offer):
    """With a discount code held: reserved for this offer and taken off; one that can no longer be used is told, with
    why and its date, and the full price applies. Unused time on a lower tier comes off too (reserve_credit). Then the summary, whose Pay goes on. A provider that is down leaves
    the code held, for a retry."""
    discount = lapsed = use = None
    if session.get(HELD_CODE):
        found = find_discount_code(session[HELD_CODE])
        use = reserve(current_user, found, offer) if found is not None else None
        if use is not None:
            discount = found
        else:
            lapsed = lapse_of(held_code_row(session[HELD_CODE]), current_user, offer) \
                or Lapsed(session[HELD_CODE], 'not_for_this', None)
    move = reserve_credit(current_user, offer, use.expected_minor if use is not None else offer.amount_minor, use)
    url, refusal = _provider_url(offer, current_user, discount, move.credit_minor)
    if refusal is not None:
        return refusal
    session.pop(HELD_CODE, None)
    return _summary_page(offer, current_user, discount, url, lapsed, move)


def _provider_url(offer, user, discount=None, credit_minor=0):
    """(the provider's checkout address, None), or (None, the page saying the provider is unavailable, or that it cannot
    be used from where the payer is). Why it is unavailable goes to the log alone."""
    if (refusal := sanctions_refusal(offer, user)) is not None:
        return None, refusal
    try:
        return adapter_for(offer.provider_kind).checkout(offer, user,
                                                         url_for('payments.result', result='success', _external=True),
                                                         url_for('payments.result', result='failure', _external=True),
                                                         discount=discount, credit_minor=credit_minor), None
    except ProviderError as error:
        current_app.logger.warning(f'Checkout for offer {offer.id} ({offer.provider_kind}) by user '
                                   f'{user.id if user else None} failed: {error}')
        return None, (render_template('generic_message.html', title=_('Payment unavailable'),
                                      message=_('The payment provider is unavailable at the moment. Please try again '
                                                'later.')), 503)


def _summary_page(offer, user, discount, url, lapsed=None, move=None):
    """The page between choosing and paying: what it costs, and a Pay link to the provider's `url`."""
    return render_template('payments/summary.html', title=_('Before you pay'),
                           summary=summarise(offer, user, discount, url, lapsed, move), pay_url=url,
                           back_url=safe_redirect_target(request.form.get('next'), url_for('payments.donations')))


@bp.route('/donations/subscriptions/<int:subscription_id>/cancel', methods=['POST'])
@clearnet_only('main.index')
@login_required
def cancel(subscription_id):
    """The member stops a subscription of their own; what is paid for still runs out. Gifts, complimentary membership
    and reward periods are no payments, so there is nothing to cancel."""
    # Locked until committed: a second request at once waits, then finds it cancelled, so a yearly refund is told once
    subscription = MemberSubscription.query.filter_by(id=subscription_id, user_id=current_user.id, status='active') \
        .with_for_update(of=MemberSubscription).first()
    if subscription is None or subscription.provider_kind in NOT_CANCELLED or subscription.ends_at is not None:
        abort(404)
    try:
        dues = cancel_subscription(subscription)
    except ProviderError:
        flash(_('The payment provider is unavailable at the moment. Please try again later.'), 'error')
        return _back()
    offer = _offer(subscription.offer_id)
    held = held_until(current_user, offer.offer_group) if offer is not None and subscription.status == 'ended' else None
    if subscription.ends_at:
        flash(_('Your subscription will run until %(date)s.', date=subscription.ends_at.strftime('%Y-%m-%d')))
    elif held is not None and held > utcnow():
        flash(_('Your subscription was cancelled before its first payment. What you already had runs until %(date)s.',
                date=held.strftime('%Y-%m-%d')))
    else:
        flash(_('Your regular donation has been cancelled.'))
    for due in dues:
        flash(_('We will refund %(amount)s for the time you paid for after that.',
                amount=money(due.amount_minor, due.currency)))
    return _back()


@bp.route('/donations/billing', methods=['POST'])
@clearnet_only('main.index')
@login_required
def billing():
    """Send the member to Stripe's portal for their card. Anybody who has never paid by Stripe has nothing there."""
    if not current_user.stripe_customer_id:
        flash(_('You do not have a donation to manage yet.'))
        return _back()
    try:
        return redirect(adapter_for('stripe').billing_portal_url(current_user.stripe_customer_id,
                                                                 url_for('payments.donations', _external=True)))
    except ProviderError:
        flash(_('The billing portal is unavailable at the moment. Please try again later.'), 'error')
        return _back()


@bp.route('/donations/return/<result>')
def result(result):
    """Where a provider sends the browser back to. It only shows a message: the webhook is what grants."""
    if result not in ('success', 'failure'):
        abort(404)
    joining = current_user.is_anonymous and paid_registration(current_storefront())
    return render_template('user/stripe_result.html', result=result, joining=joining)


@bp.route('/stripe_result/<result>')
def result_before_this_release(result):
    """Where a checkout begun before this release comes back."""
    return redirect(url_for('payments.result', result=result))
