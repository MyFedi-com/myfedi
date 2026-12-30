"""/admin/payments: how this instance takes money. The payment providers, the offers members pay for, gift, discount and
referral codes, complimentary membership, and the ledger.

A credential goes in through a form and never comes back out: password fields render no value, a blank field keeps what
is stored, and a refusal from the provider leaves the old credentials in place. A manager may not use these pages to
give themselves a role whose permissions they lack: `_providers_admins_alone` and `_admins_alone` say what is left to
admins.
"""
import secrets
from fractions import Fraction
from datetime import datetime

from babel.numbers import list_currencies
from flask import abort, current_app, flash, redirect, request, url_for
from flask_babel import _
from flask_login import current_user
from flask_wtf import FlaskForm
from sqlalchemy import func, or_, select

from app.extensions import db
from app.admin import bp
from app.admin.scope import scope_for
from app.admin.forms import BtcpayCredentialsForm, BtcpayOfferForm, ComplimentaryForm, DefaultBenefitForm, EndRefundedForm, \
    GiftCodeForm, OrganizerRewardForm, \
    LinkOfferForm, MembershipForm, OfferForm, PaymentSettingsForm, PaypalCredentialsForm, PaypalOfferForm, ReferralCodeForm, \
    StripeCredentialsForm
from app.complimentary import KIND as COMPLIMENTARY, complimentary_offer, end_complimentary, grant_complimentary
from app.models import DomainConfig, Role, SiteDomain, User, utcnow
from app.tables.payments import MemberSubscription, Offer, OfferDomain, Payment, PaymentProvider, PromoCode, \
    PromoCodeUse
from app.local_names import local_named, split_local_name
from app.organizer_reward import (PAYING_PROVIDERS, CODE_QUOTA_SETTING, LIFETIME_CAP_SETTING, OFFERS_SETTING, THRESHOLD_SETTING,
                                  code_quota, lifetime_cap, reward_offers, threshold)
from app.payments.adapters import adapter_for
from app.payments.signup_domain import domain_fault, signup_fault
from app.referral import MAX_PER_CODE_SETTING
from app.payments.adapters.base import ProviderError
from app.payments.screening import blocked_countries
from app.payments.adapters.btcpay_adapter import REQUIRED_EVENTS as BTCPAY_EVENTS, REQUIRED_PERMISSIONS as BTCPAY_PERMISSIONS, \
    from_minor, to_minor
from app.payments.adapters.stripe_adapter import REQUIRED_EVENTS
from app.payments.adapters.paypal_adapter import REQUIRED_EVENTS as PAYPAL_EVENTS
from app.payments.credentials import CredentialsUnavailable, credentials_available, seal, unseal
from app.payments.code_text import normalise
from app.payments.core import end_refunded, refresh_access
from app.member_sites import offer_site_changed
from app.roles import describe_scopes, may_attach, may_manage_offer, permission_scopes, set_offer_roles
from app.payments.discounts import DISCOUNT_KINDS
from app.payments.gifts import AUTO, REFERRAL_BENEFIT_SETTING, Benefit, default_referral_choice, \
    deletable as gift_deletable, delete_gift_code, referral_benefit, referral_tiers
from app.payments.offers import LINK, money, offers_changed, offers_on, period_text
from app.storefront import clear_domain_cache, domain_rows
from app.tables.member_sites import site_role_ids
from app.tier_roles import offer_roles, sync_tier_roles
from app.utils import get_setting, login_required, permission_required, render_template, roles_with, set_setting

LEDGER_PAGE = 50
CURRENCY_SETTING = 'payment_currency'
RETENTION_SETTING = 'payment_retention_days'
STATUSES = ('paid', 'refunded', 'mismatch')
# No 0/o or 1/l, which are misread when a code is read out
CODE_ALPHABET, CODE_LENGTH, TYPED_CODE_MINIMUM = 'abcdefghjkmnpqrstuvwxyz23456789', 12, 8


def _stored_stripe() -> dict:
    """What is stored, or nothing: a value the key cannot open can only be replaced."""
    row = PaymentProvider.query.filter_by(kind='stripe').first()
    if row is None or not row.credentials:
        return {}
    try:
        return unseal(row.credentials)
    except CredentialsUnavailable:
        return {}


def _stripe_source() -> str:
    """Where the Stripe credentials in use come from: `stored`, `environment` or `none`."""
    row = PaymentProvider.query.filter_by(kind='stripe').first()
    if row is not None and row.credentials:
        return 'stored'
    return 'environment' if current_app.config.get('STRIPE_SECRET_KEY') else 'none'


def _stored_paypal() -> dict:
    """PayPal's stored credentials, or nothing."""
    return _stored_btcpay('paypal')


def _stored_btcpay(kind='btcpay') -> dict:
    """A provider's stored credentials, or nothing: a value the key cannot open can only be replaced."""
    row = PaymentProvider.query.filter_by(kind=kind).first()
    if row is None or not row.credentials:
        return {}
    try:
        return unseal(row.credentials)
    except CredentialsUnavailable:
        return {}


def _btcpay_form() -> BtcpayCredentialsForm:
    """The BTCPay form filled from its stored settings, never its credentials. The blocked countries are the defaults
    until some are saved.
    """
    row = PaymentProvider.query.filter_by(kind='btcpay').first()
    settings = dict(row.settings or {}) if row else {}
    settings['blocked_countries'] = ' '.join(sorted(blocked_countries(settings)))
    return BtcpayCredentialsForm(enabled=row.enabled if row else True, **settings)


def _paypal_form() -> PaypalCredentialsForm:
    """The PayPal form filled from its stored settings, never its credentials."""
    row = PaymentProvider.query.filter_by(kind='paypal').first()
    return PaypalCredentialsForm(enabled=row.enabled if row else True, **(row.settings or {} if row else {}))


def _home_row() -> SiteDomain | None:
    """The primary domain's row, or None before the domains page has made one."""
    return SiteDomain.query.filter_by(is_primary=True).first()


def _membership_tiers(row: SiteDomain | None) -> list[Offer]:
    """What joining the primary domain may cost: subscriptions usable there."""
    if row is None:
        return []
    return [offer for offer in offers_on(row.id, row.is_onion) if offer.kind == 'subscription']


def _membership_form(row: SiteDomain | None) -> MembershipForm:
    """The form for charging for membership on the primary domain."""
    form = MembershipForm(membership=bool(row and row.paid_membership),
                          membership_offer_id=(row.registration_offer_id if row else None) or 0,
                          membership_grace_days=row.lapse_grace_days if row and row.paid_membership else 3)
    form.membership_offer_id.choices = [(0, _('None'))] + [(offer.id, offer.title) for offer in _membership_tiers(row)]
    return form


def _offers_on_picked() -> tuple[list[Offer], dict[int, str], int | None]:
    """The offers the page lists: those on the domain the admin picker picked, or every one for "All" (an offer with no
    domains is on all of them); the domains each is on, as the page says it; and the domain picked. A domain the
    picker may not name here (a local-only one) is counted, never named.
    """
    scope = scope_for('manage monetization')
    query = Offer.query.filter(Offer.provider_kind != COMPLIMENTARY)
    if scope.picked is not None:
        query = query.filter(or_(Offer.id.not_in(select(OfferDomain.offer_id)), Offer.id.in_(
            select(OfferDomain.offer_id).where(OfferDomain.site_domain_id == scope.picked))))
    names = dict(scope.choices)
    named: dict[int, list[str]] = {}
    unnamed: dict[int, int] = {}
    for offer_id, site_domain_id in db.session.execute(db.select(OfferDomain.offer_id, OfferDomain.site_domain_id)
                                                       .order_by(OfferDomain.site_domain_id)):
        if site_domain_id in names:
            named.setdefault(offer_id, []).append(names[site_domain_id])
        else:
            unnamed[offer_id] = unnamed.get(offer_id, 0) + 1
    domains = {offer_id: ', '.join(named.get(offer_id, []) +
                                   ([_('%(count)d more', count=unnamed[offer_id])] if offer_id in unnamed else []))
               for offer_id in named.keys() | unnamed.keys()}
    return query.order_by(Offer.offer_group, Offer.position, Offer.id).all(), domains, scope.picked


def _page(stripe_form=None, settings_form=None, btcpay_form=None, paypal_form=None, membership_form=None):
    """The payments page, with any form a POST refused passed in so that its errors show."""
    home = _home_row()
    offers, offer_domains, offers_picked = _offers_on_picked()
    paypal = PaymentProvider.query.filter_by(kind='paypal').first()
    row = PaymentProvider.query.filter_by(kind='stripe').first()
    btcpay = PaymentProvider.query.filter_by(kind='btcpay').first()
    stripe_form = stripe_form or StripeCredentialsForm(enabled=row.enabled if row else True)
    settings_form = settings_form or PaymentSettingsForm(retention_days=get_setting(RETENTION_SETTING))
    return render_template('admin/payments.html', title=_('Payments'), roles_with=roles_with('manage monetization'),
                           key_set=credentials_available(), source=_stripe_source(), stripe_form=stripe_form,
                           complimentary_offer=Offer.query.filter_by(provider_kind=COMPLIMENTARY).order_by(Offer.id).first(),
                           settings_form=settings_form, offers=offers, offer_domains=offer_domains,
                           offers_picked=offers_picked, signup_warnings=_signup_warnings(),
                           import_form=FlaskForm(), currency=get_setting(CURRENCY_SETTING),
                           webhook_url=url_for('payments.payment_webhook', kind='stripe', _external=True),
                           required_events=REQUIRED_EVENTS, retention=get_setting(RETENTION_SETTING),
                           btcpay_form=btcpay_form or _btcpay_form(), btcpay_connected=bool(btcpay and btcpay.credentials),
                           btcpay_webhook_url=url_for('payments.payment_webhook', kind='btcpay', _external=True),
                           btcpay_events=BTCPAY_EVENTS, btcpay_permissions=BTCPAY_PERMISSIONS,
                           paypal_form=paypal_form or _paypal_form(), paypal_connected=bool(paypal and paypal.credentials),
                           paypal_webhook_url=url_for('payments.payment_webhook', kind='paypal', _external=True),
                           paypal_events=PAYPAL_EVENTS, home=home,
                           membership_form=membership_form or _membership_form(home))


@bp.route('/payments', methods=['GET'])
@login_required
@permission_required('manage monetization')
def admin_payments():
    """The payments page."""
    return _page()


@bp.route('/payments/stripe', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_stripe():
    """Save Stripe's credentials and whether it is on. New credentials are tried against Stripe first; a refusal changes
    nothing.
    """
    if (refusal := _providers_admins_alone()) is not None:
        flash(refusal, 'error')
        return redirect(url_for('admin.admin_payments'))
    form = StripeCredentialsForm()
    if not form.validate_on_submit():
        return _page(stripe_form=form)
    if not credentials_available():
        flash(_('Credentials cannot be stored until PAYMENT_SECRETS_KEY is set.'), 'error')
        return redirect(url_for('admin.admin_payments'))
    row = PaymentProvider.query.filter_by(kind='stripe').first() or PaymentProvider(kind='stripe')
    values = _stored_stripe()
    entered = {name: field.data for name, field in (('secret_key', form.secret_key),
                                                    ('webhook_secret', form.webhook_secret)) if field.data}
    if entered:
        values = {**values, **entered}
        try:
            adapter_for('stripe').check_credentials(values)
        except ProviderError:
            flash(_('Stripe refused that secret key. Nothing was changed.'), 'error')
            return redirect(url_for('admin.admin_payments'))
        row.credentials = seal(values)
    row.enabled = form.enabled.data
    db.session.add(row)
    db.session.commit()
    offers_changed()
    flash(_('Stripe settings saved.'))
    return redirect(url_for('admin.admin_payments'))


@bp.route('/payments/btcpay', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_btcpay():
    """Save BTCPay Server's address, credentials and settings. Turned on, they are tried first; a refusal changes
    nothing.
    """
    if (refusal := _providers_admins_alone()) is not None:
        flash(refusal, 'error')
        return redirect(url_for('admin.admin_payments'))
    form = BtcpayCredentialsForm()
    if not form.validate_on_submit():
        return _page(btcpay_form=form)
    if not credentials_available():
        flash(_('Credentials cannot be stored until PAYMENT_SECRETS_KEY is set.'), 'error')
        return redirect(url_for('admin.admin_payments'))
    row = PaymentProvider.query.filter_by(kind='btcpay').first() or PaymentProvider(kind='btcpay')
    settings = {'url': form.url.data or '', 'onion_url': form.onion_url.data or '', 'store_id': form.store_id.data or '',
                'blocked_countries': form.blocked_countries.data or ''}
    secrets = {**_stored_btcpay(), **{name: field.data for name, field in (('api_key', form.api_key),
                                                                           ('webhook_secret', form.webhook_secret)) if field.data}}
    if form.enabled.data:
        try:
            adapter_for('btcpay').check_credentials({**settings, **secrets})
        except (ProviderError, KeyError):
            flash(_('BTCPay Server refused those details, or could not be reached. Nothing was changed.'), 'error')
            return redirect(url_for('admin.admin_payments'))
    row.settings = settings
    if secrets:
        row.credentials = seal(secrets)
    row.enabled = form.enabled.data
    db.session.add(row)
    db.session.commit()
    offers_changed()
    flash(_('BTCPay settings saved.'))
    return redirect(url_for('admin.admin_payments'))


@bp.route('/payments/paypal', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_paypal():
    """Save PayPal's credentials and settings. Turned on, they are tried first; a refusal changes nothing."""
    if (refusal := _providers_admins_alone()) is not None:
        flash(refusal, 'error')
        return redirect(url_for('admin.admin_payments'))
    form = PaypalCredentialsForm()
    if not form.validate_on_submit():
        return _page(paypal_form=form)
    if not credentials_available():
        flash(_('Credentials cannot be stored until PAYMENT_SECRETS_KEY is set.'), 'error')
        return redirect(url_for('admin.admin_payments'))
    row = PaymentProvider.query.filter_by(kind='paypal').first() or PaymentProvider(kind='paypal')
    settings = {'webhook_id': form.webhook_id.data or '', 'sandbox': form.sandbox.data}
    secrets = {**_stored_paypal(), **{name: field.data for name, field in (('client_id', form.client_id),
                                                                           ('client_secret', form.client_secret)) if field.data}}
    if form.enabled.data:
        try:
            adapter_for('paypal').check_credentials({**settings, **secrets})
        except ProviderError:
            flash(_('PayPal refused those details, or could not be reached. Nothing was changed.'), 'error')
            return redirect(url_for('admin.admin_payments'))
    row.settings = settings
    if secrets:
        row.credentials = seal(secrets)
    row.enabled = form.enabled.data
    db.session.add(row)
    db.session.commit()
    offers_changed()
    flash(_('PayPal settings saved.'))
    return redirect(url_for('admin.admin_payments'))


@bp.route('/payments/stripe/import', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_stripe_import():
    """Bring a site's Stripe setup in from its environment, and read the prices of offers that have none."""
    if (refusal := _providers_admins_alone()) is not None:
        flash(refusal, 'error')
        return redirect(url_for('admin.admin_payments'))
    """Bring a site's Stripe setup in from its environment (C5). Running it again changes nothing already there."""
    if not credentials_available():
        flash(_('Credentials cannot be stored until PAYMENT_SECRETS_KEY is set.'), 'error')
        return redirect(url_for('admin.admin_payments'))
    row = PaymentProvider.query.filter_by(kind='stripe').first()
    if (row is None or not row.credentials) and current_app.config.get('STRIPE_SECRET_KEY'):
        row = row or PaymentProvider(kind='stripe')
        row.credentials = seal({'secret_key': current_app.config['STRIPE_SECRET_KEY'],
                                'webhook_secret': current_app.config.get('WEBHOOK_SIGNING_SECRET') or ''})
        db.session.add(row)
        db.session.commit()
    if _describe_legacy_offers():
        flash(_('Stripe settings imported.'))
    else:
        flash(_('Stripe settings imported, but some prices could not be read. Open those offers and save them.'), 'warning')
    offers_changed()
    return redirect(url_for('admin.admin_payments'))


def _describe_legacy_offers() -> bool:
    """Fill in the price of each Stripe offer stored without one. False when some could not be read."""
    adapter = adapter_for('stripe')
    complete = True
    for offer in Offer.query.filter_by(provider_kind='stripe', amount_minor=None).all():
        try:
            _apply_price(offer, adapter.describe_price(offer.provider_price_id))
        except (ProviderError, CurrencyRefused):
            complete = False
    db.session.commit()
    return complete


class CurrencyRefused(Exception):
    """A provider's price is in another currency than the one this instance uses."""


def _apply_price(offer: Offer, price: dict) -> None:
    """Set an offer's amount, currency and interval from its provider's price, so they cannot disagree with what it
    charges. The first price read sets the instance's one currency; another currency raises CurrencyRefused.
    """
    currency = get_setting(CURRENCY_SETTING)
    if currency and currency != price['currency']:
        raise CurrencyRefused()
    if not currency:
        set_setting(CURRENCY_SETTING, price['currency'])
    offer.amount_minor = price['amount_minor']
    offer.currency = price['currency']
    offer.interval = price['interval']
    offer.kind = 'subscription' if price['interval'] else 'donation'


@bp.route('/payments/membership', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_membership():
    """The default domain's members pay, or no longer do (`SiteDomain.set_paid_membership`)."""
    row = _home_row()
    if row is None:
        flash(_('This site has no domain settings yet: add its domain on the domains page first.'), 'error')
        return redirect(url_for('admin.admin_payments'))
    form = _membership_form(row)
    if not form.validate_on_submit():
        return _page(membership_form=form)
    tiers = {offer.id for offer in _membership_tiers(row)}
    if form.membership.data:
        if form.membership_offer_id.data not in tiers:
            flash(_('Choose a subscription that is on offer here.'), 'error')
            return redirect(url_for('admin.admin_payments'))
        row.set_paid_membership(True)
        row.registration_offer_id = form.membership_offer_id.data
        row.lapse_grace_days = form.membership_grace_days.data
    else:
        row.set_paid_membership(False)
    db.session.commit()
    clear_domain_cache()
    flash(_('Membership saved.'))
    return redirect(url_for('admin.admin_payments'))


def _gift_tiers() -> list[Offer]:
    """What a gift may be a free period of: the subscriptions on offer."""
    return Offer.query.filter_by(kind='subscription', active=True).order_by(Offer.offer_group, Offer.position, Offer.id).all()


def _tier_choices(none: bool = False) -> list[tuple[int, str]]:
    """The gift tiers as form choices, after a None choice when `none`."""
    return ([(0, _('None'))] if none else []) + [(offer.id, offer.title) for offer in _gift_tiers()]


def _organizer_choices() -> list[tuple[int, str]]:
    """The tiers the organizer reward may be for: the subscriptions on offer, not the hidden complimentary one, and
    those already chosen but no longer sold, which still qualify their members and must survive a save.
    """
    choices = [(offer.id, offer.title) for offer in _gift_tiers() if offer.provider_kind != COMPLIMENTARY]
    offered = {offer_id for offer_id, _title in choices}
    kept = [offer_id for offer_id in reward_offers() if offer_id not in offered]
    titles = dict(db.session.execute(db.select(Offer.id, Offer.title).where(Offer.id.in_(kept))).all()) if kept else {}
    return choices + [(offer_id, _('%(tier)s (no longer sold)', tier=titles[offer_id])) for offer_id in kept]


def _organizer_form() -> OrganizerRewardForm:
    """The organizer reward form, filled from the stored settings."""
    form = OrganizerRewardForm(offers=reward_offers(), threshold=threshold(), code_quota=code_quota(),
                               lifetime_cap=lifetime_cap())
    form.offers.choices = _organizer_choices()
    return form


def _codes_page(default_form=None, code_form=None, organizer_form=None):
    """The codes page, with any form a POST refused passed in so that its errors show. It says what each code gives; a
    referral code without a benefit of its own takes the default on the way, which is why this commits.
    """
    codes = PromoCode.query.order_by(PromoCode.owner_id.isnot(None), PromoCode.created_at.desc(), PromoCode.id.desc()).all()
    uses = dict(db.session.execute(db.select(PromoCodeUse.promo_code_id, func.count())
                                   .group_by(PromoCodeUse.promo_code_id)).all())
    owners = {user.id: user for user in User.query.filter(User.id.in_(
        {code.owner_id or code.assigned_to for code in codes if code.owner_id or code.assigned_to}))}
    tiers = {offer.id: offer.title for offer in Offer.query.all()}
    if default_form is None:
        chosen = default_referral_choice()
        default_form = DefaultBenefitForm(benefit=_choice_of(chosen['kind'], chosen.get('offer_id'),
                                                             chosen.get('discount_id')),
                                          periods=chosen.get('periods'))
    default_form.benefit.choices = _benefit_choices(None, own=False)
    gives = {code.id: _describe(referral_benefit(code, owners[code.owner_id].home_domain()))
             for code in codes if code.owner_id in owners}
    offers = {offer.id: offer for offer in Offer.query.all()}
    gives.update({code.id: _describe(Benefit(offer=offers[code.offer_id], periods=code.periods))
                  for code in codes if code.owner_id is None and code.kind == 'gift' and code.offer_id in offers
                  and code.periods})
    db.session.commit()
    code_form = code_form or GiftCodeForm()
    code_form.offer_id.choices = _tier_choices(none=True)
    organizer_form = organizer_form or _organizer_form()
    return render_template('admin/payments_codes.html', title=_('Codes'), codes=codes, uses=uses, owners=owners, gives=gives,
                           tiers=tiers, default_form=default_form, code_form=code_form, organizer_form=organizer_form,
                           currency=get_setting(CURRENCY_SETTING), price_warnings=_price_warnings(),
                           roles_with=roles_with('manage monetization'),
                           deletable={code.id for code in codes if gift_deletable(code)})


MONTHS = {'month': 1, 'year': 12}


def _price_warnings() -> list[str]:
    """The organizer reward's price warning: a member could refer accounts they pay for themselves, so the threshold's
    number of referred members at the cheapest price should cost more than a qualifying tier is worth. One line for
    each qualifying tier where they do not, compared a month at a time and in one currency.
    """
    chosen = reward_offers()
    if not chosen:
        return []
    priced = Offer.query.filter(Offer.kind == 'subscription', Offer.active.is_(True),
                                Offer.provider_kind.in_(PAYING_PROVIDERS), Offer.amount_minor.isnot(None),
                                Offer.interval.in_(tuple(MONTHS))).all()
    monthly = {offer.id: Fraction(offer.amount_minor, MONTHS[offer.interval]) for offer in priced}
    needed, lines = threshold(), []
    for offer in Offer.query.filter(Offer.id.in_(chosen)).order_by(Offer.id):
        if offer.id not in monthly:   # given free, or priced by no month or year: nothing to weigh
            continue
        cheapest = min((other for other in priced if other.currency == offer.currency),
                       key=lambda other: (monthly[other.id], other.id))
        if needed * monthly[cheapest.id] <= monthly[offer.id]:
            lines.append(_('%(num)d referred members on %(cheapest)s, at %(each)s a month each, cost no more than '
                           '%(tier)s at %(price)s a month: a member could pay for them and come out ahead. Make the '
                           'threshold higher.', num=needed, cheapest=cheapest.title,
                           each=money(round(monthly[cheapest.id]), offer.currency), tier=offer.title,
                           price=money(round(monthly[offer.id]), offer.currency)))
    return lines


def _editable_offer(offer_id: int) -> Offer:
    """An offer the admin may edit or delete, or a 404 for the hidden complimentary one, which only grants name. One a
    manager may not hand out sends them back to the payments page.
    """
    offer = db.session.get(Offer, offer_id)
    if offer is None or offer.provider_kind == COMPLIMENTARY:
        abort(404)
    refusal = _admins_alone([offer])
    if refusal is not None:
        flash(refusal, 'error')
        abort(redirect(url_for('admin.admin_payments')))
    return offer


def _subscriptions() -> list[Offer]:
    """Every subscription, on offer or not, but the complimentary one."""
    return Offer.query.filter(Offer.kind == 'subscription', Offer.provider_kind != COMPLIMENTARY).all()


def _offers_reached(kind: str | None, offer_id: int | None) -> list[Offer]:
    """The subscriptions a code hands out: its tier; for a discount for any offer, every one."""
    if offer_id:
        offer = db.session.get(Offer, offer_id)
        return [offer] if offer is not None else []
    return _subscriptions() if kind in DISCOUNT_KINDS else []


def _benefit_reach(choice: str | None) -> list[Offer]:
    """The subscriptions a referral benefit (a `_choice_of` value) hands out: automatic may pick any."""
    kind, _sep, number = (choice or '').partition(':')
    if kind == AUTO:
        return _subscriptions()
    if kind == 'gift' and number.isdigit():
        return _offers_reached('gift', int(number))
    if kind == 'discount' and number.isdigit():
        code = db.session.get(PromoCode, int(number))
        return _offers_reached(code.kind, code.offer_id) if code is not None else []
    return []


def _providers_admins_alone() -> str | None:
    """Why the signed-in manager may not change the payment providers, or None: a provider's credentials or webhook
    secret could forge payments, and so the role a tier carries. While any subscription (or complimentary membership)
    carries a role they could not attach, only an admin may.
    """
    locked = sorted({offer.title for offer in Offer.query.filter_by(kind='subscription')
                     if not may_manage_offer(current_user, offer)})
    if not locked:
        return None
    return _('Only an admin can change the payment providers while %(tiers)s gives a role whose permissions you do not '
             'hold.', tiers=', '.join(locked))


def _admins_alone(offers) -> str | None:
    """Why the signed-in manager may not hand out or reprice `offers`, or None: one carries a role they could not
    attach, so this would let them give it to themselves.
    """
    locked = sorted({offer.title for offer in offers if not may_manage_offer(current_user, offer)})
    if not locked:
        return None
    return _('Only an admin can do this for %(tiers)s: it gives a role whose permissions you do not hold.',
             tiers=', '.join(locked))


def _still_charged(user: User) -> bool:
    """Whether a provider will charge the account again: a subscription that renews by itself and is not cancelled.
    Complimentary membership takes no payment, so it waits until that has been stopped.
    """
    return any(row.ends_at is None and row.provider_kind != COMPLIMENTARY
               and not getattr(adapter_for(row.provider_kind), 'prepaid', False)
               for row in MemberSubscription.query.filter_by(user_id=user.id, status='active'))


@bp.route('/payments/complimentary/<int:user_id>', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_complimentary(user_id):
    """Give a local account complimentary membership, or end it. Every admin keeps theirs while they are one."""
    user = db.session.get(User, user_id)
    if user is None or user.deleted or not user.is_local():
        abort(404)
    form = ComplimentaryForm()
    if form.validate_on_submit() and (form.grant.data or form.end.data):   # a button pressed, or nothing to do
        if form.end.data and user.is_admin():
            flash(_("An admin's complimentary membership stays while they are an admin."), 'error')
        elif form.end.data:
            if end_complimentary(user):
                refresh_access(user)
                sync_tier_roles(user)
                flash(_('Complimentary membership ended.'))
        elif user.registration_pending_since is not None:
            flash(_('This account has not finished joining.'), 'error')
        elif _still_charged(user):
            flash(_('A provider still charges this account. Cancel its subscription first.'), 'error')
        elif (refusal := _admins_alone([complimentary_offer()])) is not None:
            flash(refusal, 'error')
        else:
            grant_complimentary(user)
            sync_tier_roles(user)
            flash(_('Complimentary membership given.'))
        db.session.commit()
    return redirect(url_for('admin.admin_user_edit', user_id=user.id))


@bp.route('/payments/subscriptions/<int:subscription_id>/end', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_end_refunded(subscription_id):
    """End a local account's paid plan whose payment an admin refunded in full where its provider does not tell us, such
    as a bitcoin refund made outside its invoice. The row is locked, so a second request at once finds it ended.
    """
    subscription = MemberSubscription.query.filter_by(id=subscription_id, status='active') \
        .with_for_update(of=MemberSubscription).first()
    user = db.session.get(User, subscription.user_id) if subscription is not None else None
    if subscription is None or subscription.provider_kind not in PAYING_PROVIDERS or user is None or user.deleted \
            or not user.is_local():
        abort(404)
    if EndRefundedForm().validate_on_submit():
        end_refunded(subscription)
        flash(_('The plan has ended, and its payment is recorded as refunded.'))
    else:
        db.session.rollback()   # lets the lock go
        flash(_('Tick the box to confirm its payment was refunded in full.'), 'error')
    return redirect(url_for('admin.admin_user_edit', user_id=user.id, _anchor='paid-plans'))


@bp.route('/payments/codes', methods=['GET'])
@login_required
@permission_required('manage monetization')
def admin_payments_codes():
    """Gift codes and members' referral codes."""
    return _codes_page()


@bp.route('/payments/codes/default', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_codes_default():
    """Save what a referral code gives when it has no benefit of its own."""
    form = DefaultBenefitForm()
    form.benefit.choices = _benefit_choices(None, own=False)
    if not form.validate_on_submit():
        return _codes_page(default_form=form)
    refusal = _admins_alone(_benefit_reach(form.benefit.data))
    if refusal is not None:
        form.benefit.errors = list(form.benefit.errors) + [refusal]
        return _codes_page(default_form=form)
    kind, _sep, number = form.benefit.data.partition(':')
    chosen = {'kind': kind}
    if kind == 'gift':
        chosen.update(offer_id=int(number), periods=form.periods.data or None)
    elif kind == 'discount':
        chosen['discount_id'] = int(number)
    set_setting(REFERRAL_BENEFIT_SETTING, chosen)
    flash(_('Default saved.'))
    return redirect(url_for('admin.admin_payments_codes'))


@bp.route('/payments/codes/organizer', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_codes_organizer():
    """The organizer referral reward's settings."""
    form = OrganizerRewardForm()
    form.offers.choices = _organizer_choices()
    if not form.validate_on_submit():
        return _codes_page(organizer_form=form)
    # A qualifying tier is free to its organizers, so choosing one, or undoing an admin's choice of one, is handing it
    # out: it must be a tier the manager could hand out
    changed = set(form.offers.data or []) ^ set(reward_offers())
    refused = False
    if (refusal := _admins_alone(Offer.query.filter(Offer.id.in_(changed)).all())) is not None:
        form.offers.errors = list(form.offers.errors) + [refusal]
        refused = True
    per_code = int(get_setting(MAX_PER_CODE_SETTING, 0) or 0)
    if per_code and form.code_quota.data <= per_code:
        form.code_quota.errors = list(form.code_quota.errors) + [
            _('Make it more than the site\'s %(cap)d signups per code, or it gives nothing more.', cap=per_code)]
        refused = True
    if form.lifetime_cap.data and form.lifetime_cap.data < form.code_quota.data:
        form.lifetime_cap.errors = list(form.lifetime_cap.errors) + [
            _('Make it 0 (unlimited) or at least the quota per code.')]
        refused = True
    if refused:
        return _codes_page(organizer_form=form)
    set_setting(OFFERS_SETTING, list(form.offers.data or []))
    set_setting(THRESHOLD_SETTING, form.threshold.data)
    set_setting(CODE_QUOTA_SETTING, form.code_quota.data)
    set_setting(LIFETIME_CAP_SETTING, form.lifetime_cap.data)
    flash(_('Organizer reward saved.'))
    return redirect(url_for('admin.admin_payments_codes'))


def _benefit_choices(domain, own: bool) -> list[tuple[str, str]]:
    """What a referral code may give: a free period of a tier on `domain`, or a discount code that applies there (to one
    of its tiers or to any offer). The default (domain None) chooses from every tier on offer, and may be automatic:
    the cheapest tier, one billing period. `own` leaves the automatic choice out, for one member's code.
    """
    tiers = referral_tiers(domain) if domain is not None else _gift_tiers()
    tier_ids = {offer.id for offer in tiers}
    discounts = [code for code in PromoCode.query.filter(PromoCode.kind.in_(DISCOUNT_KINDS), PromoCode.owner_id.is_(None))
                 .order_by(PromoCode.code) if code.offer_id is None or code.offer_id in tier_ids]
    first = [] if own else [(AUTO, _('One billing period of the cheapest tier'))]
    return first + \
        [(f'gift:{offer.id}', _('A free period of %(tier)s', tier=offer.title)) for offer in tiers] + \
        [(f'discount:{code.id}', _('Discount code %(code)s', code=code.code)) for code in discounts]


def _choice_of(kind, offer_id, discount_id) -> str | None:
    """A benefit's form value: `gift:<offer id>`, `discount:<code id>`, or the kind alone."""
    return f'gift:{offer_id}' if kind == 'gift' else f'discount:{discount_id}' if kind == 'discount' else kind


def _describe(benefit: Benefit | None) -> str:
    """What a referral code gives, in words."""
    if benefit is None:
        return _('Nothing it can give: joining with it is refused')
    if benefit.discount is not None:
        return _('Discount code %(code)s', code=benefit.discount.code)
    return _('%(tier)s for %(length)s', tier=benefit.offer.title, length=period_text(benefit.periods, benefit.offer.interval))


def _code_refusal(form: GiftCodeForm, kind: str) -> str | None:
    """What a code of `kind` is missing, or None."""
    if kind == 'gift' and not (form.offer_id.data and form.periods.data):
        return _('A gift needs a tier and its number of units.')
    if kind == 'percent' and not form.percent.data:
        return _('Say how many percent it takes off, from 1 to 99.')
    if kind == 'amount' and not form.amount.data:
        return _('Say how much it takes off.')
    return None


_NO_SUCH_MEMBER = object()


def _member_named(form: GiftCodeForm):
    """The id of the local account the code is for, None for nobody's; on a name that is no local account,
    _NO_SUCH_MEMBER with the field told so. A bare name is on this storefront, name@host on that hosted domain.
    """
    if not (form.user_name.data or '').strip():
        return None
    split = split_local_name(form.user_name.data)
    user = User.query.filter(local_named(User, *split), User.deleted.is_(False)).first() if split else None
    if user is None:
        form.user_name.errors = list(form.user_name.errors) + [_('No local account is called that.')]
        return _NO_SUCH_MEMBER
    return user.id


def _apply_code(form: GiftCodeForm, code: PromoCode) -> None:
    """Copy the form's gift, discount and limits onto `code`, keeping only what its kind uses."""
    code.offer_id = form.offer_id.data or None
    code.periods = form.periods.data if code.kind == 'gift' else None
    code.percent = form.percent.data if code.kind == 'percent' else None
    code.amount_minor = to_minor(str(form.amount.data), get_setting(CURRENCY_SETTING) or 'usd') \
        if code.kind == 'amount' else None
    code.max_uses = form.max_uses.data or None
    code.expires_at = datetime.combine(form.expires_at.data, datetime.max.time()).replace(microsecond=0) \
        if form.expires_at.data else None
    code.active = form.active.data


@bp.route('/payments/codes/add', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_codes_add():
    """Make a gift or discount code, as typed or drawn at random. A typed one too short to resist guessing is refused.
    """
    form = GiftCodeForm()
    form.offer_id.choices = _tier_choices(none=True)
    if not form.validate_on_submit():
        return _codes_page(code_form=form)
    kind = form.kind.data if form.kind.data in ('gift', 'percent', 'amount') else 'gift'
    refusal = _code_refusal(form, kind)
    if refusal is not None:
        form.kind.errors = list(form.kind.errors) + [refusal]
        return _codes_page(code_form=form)
    member = _member_named(form)
    if member is _NO_SUCH_MEMBER:
        return _codes_page(code_form=form)
    refusal = _admins_alone(_offers_reached(kind, form.offer_id.data))
    if refusal is not None:
        form.kind.errors = list(form.kind.errors) + [refusal]
        return _codes_page(code_form=form)
    text = normalise(form.code.data) or ''.join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    if len(text) < TYPED_CODE_MINIMUM:
        form.code.errors.append(_('A code needs at least %(count)d characters, so it cannot be guessed.',
                                  count=TYPED_CODE_MINIMUM))
        return _codes_page(code_form=form)
    if PromoCode.query.filter_by(code=text).first() is not None:
        form.code.errors.append(_('That code is taken.'))
        return _codes_page(code_form=form)
    code = PromoCode(code=text, kind=kind, created_by=current_user.id, created_at=utcnow(), assigned_to=member)
    _apply_code(form, code)
    db.session.add(code)
    db.session.commit()
    flash(_('Code %(code)s saved.', code=text))
    return redirect(url_for('admin.admin_payments_codes'))


@bp.route('/payments/codes/<int:code_id>', methods=['GET', 'POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_code_edit(code_id):
    """A code's gift, limits and whether it can be used; its kind stays what it was made as. A member's referral code
    gets a gift of its own.
    """
    code = db.session.get(PromoCode, code_id) or abort(404)
    if code.owner_id is not None:
        return _edit_referral_code(code)
    form = GiftCodeForm(obj=code)
    del form.code
    del form.kind
    form.offer_id.choices = _tier_choices(none=True)
    if request.method == 'GET':
        if code.expires_at:
            form.expires_at.data = code.expires_at.date()
        if code.amount_minor:
            form.amount.data = from_minor(code.amount_minor, get_setting(CURRENCY_SETTING) or 'usd')
        if code.assigned_to:
            form.user_name.data = db.session.get(User, code.assigned_to).user_name
    if request.method == 'POST' and (refusal := _admins_alone(_offers_reached(code.kind, code.offer_id) +
                                                             _offers_reached(code.kind, form.offer_id.data))):
        flash(refusal, 'error')
        return redirect(url_for('admin.admin_payments_codes'))
    if form.validate_on_submit() and _code_refusal(form, code.kind) is None \
            and (member := _member_named(form)) is not _NO_SUCH_MEMBER:
        _apply_code(form, code)
        code.assigned_to = member
        db.session.commit()
        flash(_('Code saved.'))
        return redirect(url_for('admin.admin_payments_codes'))
    owner = db.session.get(User, code.owner_id) if code.owner_id else None
    return render_template('admin/payments_code.html', title=_('Code'), code=code, owner=owner, form=form,
                           roles_with=roles_with('manage monetization'), deletable=gift_deletable(code))


@bp.route('/payments/codes/<int:code_id>/delete', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_code_delete(code_id):
    """Delete a gift code. Whoever used it keeps what it gave."""
    code = db.session.get(PromoCode, code_id)
    if not gift_deletable(code):
        abort(404)
    text = code.code
    delete_gift_code(code)
    db.session.commit()
    flash(_('Code %(code)s deleted.', code=text))
    return redirect(url_for('admin.admin_payments_codes'))


def _edit_referral_code(code: PromoCode):
    """A member's referral code: its one benefit, from what its owner's domain offers, and its own limits. One with no
    benefit of its own, or whose choice is gone, takes the default first.
    """
    owner = db.session.get(User, code.owner_id)
    referral_benefit(code, owner.home_domain())
    db.session.commit()
    form = ReferralCodeForm(obj=code)
    form.benefit.choices = _benefit_choices(owner.home_domain(), own=True)
    if request.method == 'GET':
        form.benefit.data = _choice_of(code.benefit, code.offer_id, code.discount_code_id)
        if code.expires_at:
            form.expires_at.data = code.expires_at.date()
    if request.method == 'POST' and (refusal := _admins_alone(
            _benefit_reach(_choice_of(code.benefit, code.offer_id, code.discount_code_id)) +
            _benefit_reach(form.benefit.data))):
        flash(refusal, 'error')
        return redirect(url_for('admin.admin_payments_codes'))
    if form.validate_on_submit():
        kind, _sep, number = form.benefit.data.partition(':')
        code.benefit = kind
        code.offer_id = int(number) if kind == 'gift' else None
        code.periods = form.periods.data if kind == 'gift' else None
        code.discount_code_id = int(number) if kind == 'discount' else None
        code.max_uses = form.max_uses.data or None
        code.expires_at = datetime.combine(form.expires_at.data, datetime.max.time()).replace(microsecond=0) \
            if form.expires_at.data else None
        code.active = form.active.data
        db.session.commit()
        flash(_('Code saved.'))
        return redirect(url_for('admin.admin_payments_codes'))
    return render_template('admin/payments_referral_code.html', title=_('Code'), code=code, owner=owner, form=form,
                           roles_with=roles_with('manage monetization'))


@bp.route('/payments/settings', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_settings():
    """Save how long payment records are kept."""
    form = PaymentSettingsForm()
    if not form.validate_on_submit():
        return _page(settings_form=form)
    set_setting(RETENTION_SETTING, form.retention_days.data)
    flash(_('Settings saved.'))
    return redirect(url_for('admin.admin_payments'))


def _domain_choices() -> list[tuple[int, str]]:
    """The hosted domains, as choices for where an offer is sold."""
    return [(row.id, row.domain) for row in domain_rows() if row.id is not None]


def _fill_domains(form) -> None:
    """Fill an offer form's choices of domains: where it is sold, and its sign-up domain, which must federate."""
    form.domains.choices = _domain_choices()
    form.signup_domain_id.choices = [(0, _('The domain they sign up on'))] + \
        [(row.id, row.domain) for row in domain_rows() if row.id is not None and row.federates and not row.is_onion]
    if form.signup_domain_id.data is None:   # an offer without one, and a post that leaves it out
        form.signup_domain_id.data = 0


def _signup_domain_refused(form, offer: Offer, subscription: bool) -> bool:
    """Whether the sign-up domain the form names cannot be `offer`'s, with the reason on the form."""
    home = next((row for row in domain_rows() if row.id == form.signup_domain_id.data), None) \
        if form.signup_domain_id.data else None
    if home is None:
        return False
    fault = _('Only a subscription can have a sign-up domain.') if not subscription \
        else domain_fault(home, offer, form.offer_group.data)
    if fault is None and form.domains.data and home.id not in form.domains.data:
        fault = _('The sign-up domain must be one of the domains this is sold on.')
    if fault is not None:
        form.signup_domain_id.errors = [*form.signup_domain_id.errors, fault]
    return fault is not None


def _membership_refused(form, offer: Offer, subscription: bool) -> bool:
    """Whether what the form says members of `offer` get cannot be given, with the reasons on the form: a site to run or
    a sign-up domain."""
    refusals = []
    if form.includes_site.data and not subscription:
        refusals.append(_('Only a subscription can include a site.'))
    if form.includes_site.data != bool(offer.includes_site) and not current_user.is_admin():
        refusals.append(_('Only an admin can change this.'))
    form.includes_site.errors = [*form.includes_site.errors, *refusals]
    return _signup_domain_refused(form, offer, subscription) or bool(form.includes_site.errors)


def _signup_warnings() -> list[str]:
    """Each offer that cannot be chosen on another domain than its sign-up domain, with why."""
    offers = Offer.query.filter(Offer.active.is_(True), Offer.signup_domain_id.isnot(None)).order_by(Offer.id).all()
    faults = [(offer.title, signup_fault(offer)) for offer in offers]
    return [_('%(offer)s cannot be chosen when joining from another domain. %(reason)s', offer=title, reason=fault)
            for title, fault in faults if fault is not None]


def _names_a_paid_domain(offer: Offer) -> bool:
    """Whether a paid domain charges this offer at registration, so it must stay on offer."""
    return DomainConfig.query.filter_by(registration_offer_id=offer.id).first() is not None


def _save_offer(form: OfferForm, offer: Offer) -> bool:
    """False, with the reason on the form, if Stripe's price can't be used or a paid domain depends on this offer."""
    if not form.active.data and _names_a_paid_domain(offer):
        form.active.errors.append(_('A paid domain charges this at registration. Change the domain first.'))
        return False
    if offer.provider_price_id != form.price_id.data or offer.amount_minor is None:
        try:
            _apply_price(offer, adapter_for('stripe').describe_price(form.price_id.data))
        except ProviderError:
            form.price_id.errors.append(_('Stripe could not find that price.'))
            return False
        except CurrencyRefused:
            form.price_id.errors.append(_('That price is in a different currency from the rest of this site.'))
            return False
    if _membership_refused(form, offer, offer.kind == 'subscription'):
        return False
    offer.provider_kind = 'stripe'
    offer.title = form.title.data
    offer.provider_price_id = form.price_id.data
    offer.offer_group = form.offer_group.data
    offer.grants_donor = form.grants_donor.data
    offer.donor_days = None if offer.kind == 'subscription' else form.donor_days.data
    offer.position = form.position.data or 0
    offer.active = form.active.data
    offer.signup_domain_id = form.signup_domain_id.data or None
    _save_domains(offer, form)
    return True


def _save_link(form: LinkOfferForm, link: Offer) -> None:
    """Copy the form onto a support link, which is an offer with an address and no price."""
    link.provider_kind = link.kind = LINK
    link.offer_group = 'links'
    link.title = form.title.data
    link.url = form.url.data
    link.position = form.position.data or 0
    link.active = form.active.data
    _save_domains(link, form)


def _say_codes_off(count: int) -> None:
    """Tell the admin how many codes a change to what an offer gives has turned off, if any."""
    if count:
        flash(_('%(count)d code(s) for it were turned off: whoever made them may not hand out its roles.', count=count),
              'warning')


def _save_domains(offer: Offer, form) -> None:
    """Store `offer` with the domains its form names and whether it includes a site (a link never does), commit, and
    tell the offer caches."""
    includes_site = 'includes_site' in form and form.includes_site.data
    site_changed = includes_site != bool(offer.includes_site)
    offer.includes_site = includes_site
    db.session.add(offer)
    db.session.flush()
    OfferDomain.query.filter_by(offer_id=offer.id).delete()
    for site_domain_id in form.domains.data or []:
        db.session.add(OfferDomain(offer_id=offer.id, site_domain_id=site_domain_id))
    db.session.commit()
    if site_changed:
        _say_codes_off(offer_site_changed(current_user, offer))
    offers_changed()


def _save_btcpay_offer(form: BtcpayOfferForm, offer: Offer) -> bool:
    """Save a BTCPay offer. False, with the reason on the form, when it can't be. BTCPay prices an invoice in this
    site's one currency, which the first offer sets.
    """
    code = form.currency.data.strip().upper()
    if code not in list_currencies():
        form.currency.errors.append(_('That is not a currency.'))
        return False
    currency = get_setting(CURRENCY_SETTING)
    if currency and currency != code.lower():
        form.currency.errors.append(_('That is a different currency from the rest of this site.'))
        return False
    if not form.active.data and _names_a_paid_domain(offer):
        form.active.errors.append(_('A paid domain charges this at registration. Change the domain first.'))
        return False
    if _membership_refused(form, offer, bool(form.interval.data)):
        return False
    if not currency:
        set_setting(CURRENCY_SETTING, code.lower())
    offer.provider_kind = 'btcpay'
    offer.title = form.title.data
    offer.amount_minor = to_minor(str(form.amount.data), code)
    offer.currency = code.lower()
    offer.interval = form.interval.data or None
    offer.kind = 'subscription' if form.interval.data else 'donation'
    offer.offer_group = form.offer_group.data
    offer.grants_donor = form.grants_donor.data
    offer.donor_days = None if offer.kind == 'subscription' else form.donor_days.data
    offer.position = form.position.data or 0
    offer.active = form.active.data
    offer.signup_domain_id = form.signup_domain_id.data or None
    _save_domains(offer, form)
    return True


def _save_paypal_offer(form: PaypalOfferForm, offer: Offer) -> bool:
    """A plan's price is PayPal's, so it can't disagree with what it charges. Without one, this is a one-off at the
    amount given. False, with the reason on the form."""
    if not form.active.data and _names_a_paid_domain(offer):
        form.active.errors.append(_('A paid domain charges this at registration. Change the domain first.'))
        return False
    if _membership_refused(form, offer, bool(form.plan_id.data)):
        return False
    if form.plan_id.data:
        try:
            _apply_price(offer, adapter_for('paypal').describe_price(form.plan_id.data))
        except ProviderError:
            form.plan_id.errors.append(_('PayPal could not find that plan, or it has a trial, a setup fee or added tax.'))
            return False
        except CurrencyRefused:
            form.plan_id.errors.append(_('That plan is in a different currency from the rest of this site.'))
            return False
        offer.kind = 'subscription'
    else:
        code = (form.currency.data or '').strip().upper()
        if form.amount.data is None or code not in list_currencies():
            form.amount.errors.append(_('Give a plan, or an amount and a currency.'))
            return False
        currency = get_setting(CURRENCY_SETTING)
        if currency and currency != code.lower():
            form.currency.errors.append(_('That is a different currency from the rest of this site.'))
            return False
        if not currency:
            set_setting(CURRENCY_SETTING, code.lower())
        offer.amount_minor, offer.currency = to_minor(str(form.amount.data), code), code.lower()
        offer.interval, offer.kind = None, 'donation'
    offer.provider_kind = 'paypal'
    offer.provider_price_id = form.plan_id.data or None
    offer.title = form.title.data
    offer.offer_group = form.offer_group.data
    offer.grants_donor = form.grants_donor.data
    offer.donor_days = None if offer.kind == 'subscription' else form.donor_days.data
    offer.position = form.position.data or 0
    offer.active = form.active.data
    offer.signup_domain_id = form.signup_domain_id.data or None
    _save_domains(offer, form)
    return True


@bp.route('/payments/paypal/offers/add', methods=['GET', 'POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_paypal_offer_add():
    """Make a PayPal offer, from a plan or a one-off amount."""
    form = PaypalOfferForm(currency=(get_setting(CURRENCY_SETTING) or '').upper())
    _fill_domains(form)
    if form.validate_on_submit() and _save_paypal_offer(form, Offer()):
        flash(_('Offer saved.'))
        return redirect(url_for('admin.admin_payments'))
    return render_template('admin/payments_paypal_offer.html', title=_('Add PayPal offer'), form=form,
                           roles_with=roles_with('manage monetization'))


def _edit_paypal_offer(offer: Offer):
    """The edit page of a PayPal offer."""
    form = PaypalOfferForm(obj=offer)
    _fill_domains(form)
    if request.method == 'GET':
        form.plan_id.data = offer.provider_price_id
        form.amount.data = from_minor(offer.amount_minor, offer.currency)
        form.currency.data = offer.currency.upper()
        form.domains.data = [row.site_domain_id for row in OfferDomain.query.filter_by(offer_id=offer.id)]
    if form.validate_on_submit() and _save_paypal_offer(form, offer):
        flash(_('Offer saved.'))
        return redirect(url_for('admin.admin_payments'))
    return render_template('admin/payments_paypal_offer.html', title=_('Edit offer'), form=form, offer=offer,
                           delete_form=FlaskForm(), roles_with=roles_with('manage monetization'))


@bp.route('/payments/btcpay/offers/add', methods=['GET', 'POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_btcpay_offer_add():
    """Make a BTCPay offer."""
    form = BtcpayOfferForm(currency=(get_setting(CURRENCY_SETTING) or '').upper())
    _fill_domains(form)
    if form.validate_on_submit() and _save_btcpay_offer(form, Offer()):
        flash(_('Offer saved.'))
        return redirect(url_for('admin.admin_payments'))
    return render_template('admin/payments_btcpay_offer.html', title=_('Add BTCPay offer'), form=form,
                           roles_with=roles_with('manage monetization'))


def _edit_btcpay_offer(offer: Offer):
    """The edit page of a BTCPay offer."""
    form = BtcpayOfferForm(obj=offer)
    _fill_domains(form)
    if request.method == 'GET':
        form.amount.data = from_minor(offer.amount_minor, offer.currency)
        form.currency.data = offer.currency.upper()
        form.interval.data = offer.interval or ''
        form.domains.data = [row.site_domain_id for row in OfferDomain.query.filter_by(offer_id=offer.id)]
    if form.validate_on_submit() and _save_btcpay_offer(form, offer):
        flash(_('Offer saved.'))
        return redirect(url_for('admin.admin_payments'))
    return render_template('admin/payments_btcpay_offer.html', title=_('Edit offer'), form=form, offer=offer,
                           delete_form=FlaskForm(), roles_with=roles_with('manage monetization'))


@bp.route('/payments/links/add', methods=['GET', 'POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_link_add():
    """Make a support link."""
    form = LinkOfferForm()
    form.domains.choices = _domain_choices()
    if form.validate_on_submit():
        _save_link(form, Offer())
        flash(_('Link saved.'))
        return redirect(url_for('admin.admin_payments'))
    return render_template('admin/payments_link.html', title=_('Add link'), form=form,
                           roles_with=roles_with('manage monetization'))


@bp.route('/payments/offers/add', methods=['GET', 'POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_offer_add():
    """Make a Stripe offer from a price."""
    form = OfferForm()
    _fill_domains(form)
    if form.validate_on_submit() and _save_offer(form, Offer()):
        flash(_('Offer saved.'))
        return redirect(url_for('admin.admin_payments'))
    return render_template('admin/payments_offer.html', title=_('Add offer'), form=form,
                           roles_with=roles_with('manage monetization'))


@bp.route('/payments/offers/<int:offer_id>/edit', methods=['GET', 'POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_offer_edit(offer_id):
    """Edit an offer, on the page of its provider."""
    offer = _editable_offer(offer_id)
    if offer.kind == LINK:
        return _edit_link(offer)
    if offer.provider_kind == 'btcpay':
        return _edit_btcpay_offer(offer)
    if offer.provider_kind == 'paypal':
        return _edit_paypal_offer(offer)
    form = OfferForm(obj=offer)
    _fill_domains(form)
    if request.method == 'GET':
        form.price_id.data = offer.provider_price_id
        form.domains.data = [row.site_domain_id for row in OfferDomain.query.filter_by(offer_id=offer.id)]
    if form.validate_on_submit() and _save_offer(form, offer):
        flash(_('Offer saved.'))
        return redirect(url_for('admin.admin_payments'))
    return render_template('admin/payments_offer.html', title=_('Edit offer'), form=form, offer=offer,
                           delete_form=FlaskForm(), roles_with=roles_with('manage monetization'))


def _edit_link(link: Offer):
    """The edit page of a support link."""
    form = LinkOfferForm(obj=link)
    form.domains.choices = _domain_choices()
    if request.method == 'GET':
        form.domains.data = [row.site_domain_id for row in OfferDomain.query.filter_by(offer_id=link.id)]
    if form.validate_on_submit():
        _save_link(form, link)
        flash(_('Link saved.'))
        return redirect(url_for('admin.admin_payments'))
    return render_template('admin/payments_link.html', title=_('Edit link'), form=form, offer=link,
                           delete_form=FlaskForm(), roles_with=roles_with('manage monetization'))


@bp.route('/payments/offers/<int:offer_id>/delete', methods=['POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_offer_delete(offer_id):
    """Delete an offer nobody has paid for and no paid domain charges."""
    offer = _editable_offer(offer_id)
    if _names_a_paid_domain(offer):
        flash(_('A paid domain charges this at registration. Change the domain first.'), 'error')
    elif Payment.query.filter_by(offer_id=offer.id).first() or MemberSubscription.query.filter_by(offer_id=offer.id).first():
        flash(_('An offer somebody has paid for cannot be deleted. Stop offering it instead.'), 'error')
    else:
        db.session.delete(offer)
        db.session.commit()
        offers_changed()
        flash(_('Offer deleted.'))
    return redirect(url_for('admin.admin_payments'))


@bp.route('/payments/ledger', methods=['GET'])
@login_required
@permission_required('manage monetization')
def admin_payments_ledger():
    """The payments taken, newest first, filtered by status and offer."""
    status = request.args.get('status')
    offer_id = request.args.get('offer_id', type=int)
    page = request.args.get('page', 1, type=int)
    query = Payment.query
    if status in STATUSES:
        query = query.filter_by(status=status)
    else:
        status = None
    offer = db.session.get(Offer, offer_id) if offer_id and 0 < offer_id < 2**31 else None
    if offer:
        query = query.filter_by(offer_id=offer.id)
    payments = query.order_by(Payment.created_at.desc(), Payment.id.desc()).paginate(page=page, per_page=LEDGER_PAGE,
                                                                                    error_out=False)
    users = {user.id: user for user in User.query.filter(User.id.in_({row.user_id for row in payments.items
                                                                      if row.user_id}))}
    args = {'status': status, 'offer_id': offer.id if offer else None}
    return render_template('admin/payments_ledger.html', title=_('Payment ledger'), payments=payments, users=users,
                           statuses=STATUSES, status=status, offers=Offer.query.order_by(Offer.title).all(),
                           offer=offer, titles={row.id: row.title for row in Offer.query.all()},
                           next_url=url_for('admin.admin_payments_ledger', page=payments.next_num, **args)
                           if payments.has_next else None,
                           prev_url=url_for('admin.admin_payments_ledger', page=payments.prev_num, **args)
                           if payments.has_prev else None,
                           retention=get_setting(RETENTION_SETTING), roles_with=roles_with('manage monetization'))


@bp.route('/payments/offers/<int:offer_id>/roles', methods=['GET', 'POST'])
@login_required
@permission_required('manage monetization')
def admin_payments_offer_roles(offer_id):
    """The roles a subscription, or complimentary membership, gives its members. A role the admin may not attach is
    shown fixed, and kept as it is when the rest are saved.
    """
    offer = db.session.get(Offer, offer_id)
    if offer is None or offer.kind != 'subscription':
        abort(404)
    roles = Role.query.filter(Role.built_in.is_(False), Role.id.not_in(site_role_ids())).order_by(Role.name).all()
    carried = {role.id for role in offer_roles(offer)}
    changeable = {role.id for role in roles if may_attach(current_user, role)}
    if request.method == 'POST' and FlaskForm().validate_on_submit():
        chosen = {int(value) for value in request.form.getlist('role') if value.isdigit()}
        keep = (chosen & changeable) | (carried - changeable)
        turned_off = set_offer_roles(current_user, offer, [role for role in roles if role.id in keep])
        flash(_('Roles saved.'))
        _say_codes_off(turned_off)
        return redirect(url_for('admin.admin_payments_offer_roles', offer_id=offer.id))
    return render_template('admin/payments_offer_roles.html', title=_('Roles it gives'), offer=offer, form=FlaskForm(),
                           rows=[dict(role=role, carried=role.id in carried, changeable=role.id in changeable,
                                      scopes=describe_scopes(permission_scopes(role))) for role in roles],
                           complimentary=offer.provider_kind == COMPLIMENTARY,
                           roles_with=roles_with('manage monetization'))
