"""Stripe, behind the adapter contract. Every Stripe word stops here: core sees only app/payments/events.py.

Credentials come from the sealed provider row, and until an admin imports them from the environment (C5). Every call
passes `api_key=` and never sets `stripe.api_key`, which is shared by every thread in the process. A ProviderError names
the kind of failure and, for the operator's log, Stripe's code, the parameter it refused, its request id and its
message, with anything shaped like a key, a webhook secret or an email address masked: the message can echo part of a
key or a value we sent.
"""
import dataclasses
import hashlib
import re
from datetime import datetime, timedelta, timezone

from flask import current_app

from app.models import User, utcnow
from app.tables.payments import Offer, Payment, PaymentProvider
from app.payments.adapters.base import InvalidWebhook, ProviderError
from app.payments.credentials import CredentialsUnavailable, unseal
from app.payments.discounts import discounted
from app.payments.holding import first_charge_after
from app.payments.events import (CustomerKnown, Paid, Refunded, RenewalResumed, Renewed, SubscriptionEnded,
                                 SubscriptionStarted)

CHECKOUT_HOURS_FOR_PENDING_ACCOUNT = 23   # Stripe allows 24 at most, counted by its own clock
PAID = ('paid', 'no_payment_required')
REFUSAL_TEXT_LIMIT = 300   # Stripe's messages run to a few sentences; a log line stays one line
_SECRET_SHAPED = re.compile(r'\b(?:(?:sk|rk|pk)_(?:live|test)|whsec)_\S*')
_EMAIL_SHAPED = re.compile(r'[^\s@:]+@[^\s@]+')


def _stripe():
    import stripe  # lazy: stripe is slow to import (0.7s) and only billing uses it
    return stripe


def _refusal(error) -> ProviderError:
    """Why Stripe refused, for the log: never a key, a webhook secret or an email address, whole or in part."""
    details = ', '.join(f'{name}={value}' for name, value in (('code', getattr(error, 'code', None)),
                                                              ('param', getattr(error, 'param', None)),
                                                              ('request', getattr(error, 'request_id', None))) if value)
    message = _masked(' '.join((getattr(error, 'user_message', None) or '').split()))
    if len(message) > REFUSAL_TEXT_LIMIT:   # masked first, so the cut cannot leave half a key unmasked
        message = message[:REFUSAL_TEXT_LIMIT - 1] + '…'
    return ProviderError(f'Stripe refused: {type(error).__name__}' + (f' ({_masked(details)})' if details else '')
                         + (f': {message}' if message else ''))


def _masked(text: str) -> str:
    return _EMAIL_SHAPED.sub('[email]', _SECRET_SHAPED.sub('[key]', text))


def _text(mapping, key: str) -> str | None:
    value = mapping.get(key) if isinstance(mapping, dict) else None
    return value if isinstance(value, str) and value else None


def _mapping(mapping, key: str) -> dict:
    value = mapping.get(key) if isinstance(mapping, dict) else None
    return value if isinstance(value, dict) else {}


def _number(value) -> int | None:
    """A whole number from what Stripe holds as text or as a number, or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return int(value) if isinstance(value, str) and value.isascii() and value.isdigit() else None


def _moment(value) -> datetime | None:
    """A naive UTC time from Stripe's seconds since the epoch, or None."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return datetime.fromtimestamp(value, timezone.utc).replace(tzinfo=None)


def _first_line(invoice: dict) -> dict:
    lines = _mapping(invoice, 'lines').get('data')
    return lines[0] if isinstance(lines, list) and lines and isinstance(lines[0], dict) else {}


def _offer_id_for_price(price_id: str | None) -> int | None:
    if not price_id:
        return None
    offer = Offer.query.filter_by(provider_kind='stripe', provider_price_id=price_id).first()
    return offer.id if offer else None


def _invoice_price_id(invoice: dict) -> str | None:
    """The first line's price, wherever this webhook's API version keeps it."""
    line = _first_line(invoice)
    return _text(_mapping(line, 'price'), 'id') or _text(_mapping(_mapping(line, 'pricing'), 'price_details'), 'price')


def _session_events(session: dict) -> list:
    """What a finished checkout means. One still waiting for a delayed payment method means nothing yet."""
    if session.get('payment_status') not in PAID:
        return []
    user_id = _number(session.get('client_reference_id'))
    offer_id = _number(_mapping(session, 'metadata').get('offer_id'))
    subscription = _text(session, 'subscription')
    events = []
    customer = _text(session, 'customer')
    if customer:
        events.append(CustomerKnown(user_id, customer))
    amount, currency = _number(session.get('amount_subtotal')), _text(session, 'currency')
    amount = amount - (_number(_mapping(session, 'total_details').get('amount_discount')) or 0) if amount else amount
    reference = _text(session, 'invoice') or _text(session, 'payment_intent') or _text(session, 'id')
    if amount and currency and reference:
        events.append(Paid(reference, amount, currency, user_id, offer_id))
    if subscription:
        events.append(SubscriptionStarted(subscription, user_id, offer_id))
    return events


def _invoice_events(invoice: dict) -> list:
    amount, currency, reference = _number(invoice.get('subtotal')), _text(invoice, 'currency'), _text(invoice, 'id')
    discounts = invoice.get('total_discount_amounts')
    if amount and isinstance(discounts, list):   # what was charged: a code's amount off (plan phase 3 D5)
        amount -= sum(_number(entry.get('amount')) or 0 for entry in discounts if isinstance(entry, dict))
    if not (amount and currency and reference):
        return []
    customer = _text(invoice, 'customer')
    user = User.query.filter_by(stripe_customer_id=customer).first() if customer else None
    events = [Paid(reference, amount, currency, user.id if user else None, _offer_id_for_price(_invoice_price_id(invoice)))]
    # A subscription's invoice pays for the period on its line, which is what the subscription is paid through. The
    # current API names the subscription under parent, older ones on the invoice.
    subscription = _text(_mapping(_mapping(invoice, 'parent'), 'subscription_details'), 'subscription') \
        or _text(invoice, 'subscription')
    paid_through = _moment(_mapping(_first_line(invoice), 'period').get('end'))
    if subscription and paid_through:
        events.append(Renewed(subscription, paid_through))
    return events


def _subscription_ended_events(subscription: dict) -> list:
    reference = _text(subscription, 'id')
    return [SubscriptionEnded(reference)] if reference else []


_HANDLERS = {
    'checkout.session.completed': _session_events,
    'checkout.session.async_payment_succeeded': _session_events,
    'invoice.paid': _invoice_events,
    'customer.subscription.deleted': _subscription_ended_events,
}


def _resumed_events(data: dict) -> list:
    """A subscription that was to end at its period end and now renews again: its member turned the renewal back on in
    the billing portal. Read from the change Stripe reports (previous_attributes), so no other update counts."""
    subscription, before = _mapping(data, 'object'), _mapping(data, 'previous_attributes')
    reference = _text(subscription, 'id')
    was_ending = before.get('cancel_at_period_end') is True or before.get('cancel_at') is not None
    renews = subscription.get('cancel_at_period_end') is False and subscription.get('cancel_at') is None
    return [RenewalResumed(reference)] if reference and was_ending and renews else []


RESUME_EVENT = 'customer.subscription.updated'
CHECKOUT_EVENTS = ('checkout.session.completed', 'checkout.session.async_payment_succeeded')
REFUND_EVENT = 'charge.refunded'
REQUIRED_EVENTS = (*_HANDLERS, REFUND_EVENT)


class StripeAdapter:
    kind = 'stripe'
    prepaid = False

    def _config(self) -> dict | None:
        row = PaymentProvider.query.filter_by(kind=self.kind).first()
        if row is not None and row.credentials:
            if not row.enabled:
                return None
            try:
                return unseal(row.credentials)
            except CredentialsUnavailable:
                return None   # C4: no valid key means Stripe is off, and the site carries on
        if row is not None and not row.enabled:
            return None
        if current_app.config.get('STRIPE_SECRET_KEY'):
            return {'secret_key': current_app.config['STRIPE_SECRET_KEY'],
                    'webhook_secret': current_app.config.get('WEBHOOK_SIGNING_SECRET') or ''}
        return None

    def available(self) -> bool:
        config = self._config()
        return bool(config and config.get('secret_key'))

    def on_onion(self) -> bool:
        return False   # C11

    def _key(self) -> str:
        config = self._config()
        if not config or not config.get('secret_key'):
            raise ProviderError('Stripe is not configured')
        return config['secret_key']

    def _call(self, function, *args, **kwargs):
        stripe = _stripe()
        try:
            return function(stripe)(*args, **kwargs)
        except stripe.StripeError as error:
            raise _refusal(error) from None

    def checkout(self, offer, user, success_url: str, cancel_url: str, discount=None) -> str:
        key = self._key()
        customer = user.stripe_customer_id or None if user else None
        params = {'line_items': [{'price': offer.provider_price_id, 'quantity': 1}],
                  'mode': 'subscription' if offer.kind == 'subscription' else 'payment',
                  'metadata': {'offer_id': str(offer.id)}, 'success_url': success_url, 'cancel_url': cancel_url,
                  # Stripe takes one or the other, and asks a guest for an email itself
                  'customer': customer, 'customer_email': user.email if user and not customer else None}
        if user:
            params['client_reference_id'] = str(user.id)
        if user and user.registration_pending_since is not None:
            # Shorter than an unpaid account lasts, so nobody can pay for one already removed (plan S16)
            params['expires_at'] = int((utcnow() + timedelta(hours=CHECKOUT_HOURS_FOR_PENDING_ACCOUNT)).replace(tzinfo=timezone.utc).timestamp())
        if offer.kind == 'subscription':
            params['subscription_data'] = {'metadata': {'offer_id': str(offer.id)}}
            # PM8: first charged when what the member holds in its group runs out, at least the 48 hours ahead Stripe
            # asks of a trial: a little longer free, never shorter
            after = first_charge_after(user, offer)
            if after is not None:
                params['subscription_data']['trial_end'] = int(
                    max(after, utcnow() + timedelta(hours=48)).replace(tzinfo=timezone.utc).timestamp())
        if discount is not None:
            # The exact amount off PieFed reserved, once (plan phase 3 D6): Stripe's own percent rounding could differ
            price = discounted(discount, offer)
            if price is None:
                raise ProviderError('that code does not apply')
            coupon = self._call(lambda stripe: stripe.Coupon.create, amount_off=offer.amount_minor - price,
                                currency=offer.currency, duration='once', max_redemptions=1, api_key=key)
            params['discounts'] = [{'coupon': coupon.id}]
        session = self._call(lambda stripe: stripe.checkout.Session.create, api_key=key, **params)
        return session.url

    def parse_webhook(self, body: bytes, headers) -> tuple[str, list]:
        stripe = _stripe()
        config = self._config() or {}
        secret = config.get('webhook_secret')
        if not secret:
            raise InvalidWebhook('no signing secret')
        try:
            event = stripe.Webhook.construct_event(body.decode('utf-8'), headers.get('Stripe-Signature'), secret)
        except (ValueError, stripe.SignatureVerificationError):
            # UnicodeDecodeError and json's error are ValueErrors
            raise InvalidWebhook('not from Stripe') from None
        event = event.to_dict()   # stripe >= 13: a StripeObject is no dict (no .get)
        event_id = _text(event, 'id') or hashlib.sha256(body).hexdigest()
        if event.get('type') == RESUME_EVENT:   # read with what changed, which is beside the object
            return event_id, _resumed_events(_mapping(event, 'data'))
        handler = {**_HANDLERS, REFUND_EVENT: self._refund_events, **{kind: self._checkout_events for kind in CHECKOUT_EVENTS}}\
            .get(event.get('type')) \
            if isinstance(event.get('type'), str) else None
        return event_id, handler(_mapping(_mapping(event, 'data'), 'object')) if handler else []

    def _checkout_events(self, session: dict) -> list:
        """A checkout doesn't say what a new subscription is paid through, so Stripe is asked. Its first invoice says too,
        but may arrive before the subscription is known. A ProviderError sends the webhook back to Stripe to try again."""
        return [dataclasses.replace(event, renews_at=self._period_end(event.reference))
                if isinstance(event, SubscriptionStarted) else event for event in _session_events(session)]

    def _period_end(self, reference: str) -> datetime | None:
        subscription = self._call(lambda stripe: stripe.Subscription.retrieve, reference, api_key=self._key()).to_dict()
        items = _mapping(subscription, 'items').get('data')
        item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
        # The current API keeps the period on each item; older ones on the subscription
        return _moment(item.get('current_period_end')) or _moment(subscription.get('current_period_end'))

    def _refund_events(self, charge: dict) -> list:
        """A whole refund only: part of one leaves the payment standing. A one-off is recorded by its payment intent and
        a subscription's payment by its invoice, which the current API no longer names on a charge, so Stripe is asked.
        A ProviderError here sends the webhook back to Stripe to try again."""
        if charge.get('refunded') is not True:
            return []
        intent = _text(charge, 'payment_intent')
        invoice = _text(charge, 'invoice')
        if not invoice and intent and not Payment.query.filter_by(provider_kind=self.kind, provider_reference=intent).first():
            found = self._call(lambda stripe: stripe.InvoicePayment.list,
                               payment={'type': 'payment_intent', 'payment_intent': intent}, limit=1, api_key=self._key())
            invoice = found.data[0].invoice if found.data else None
        return [Refunded(reference) for reference in (invoice, intent) if reference]

    def cancel_at_period_end(self, reference: str) -> datetime:
        """Stop renewing, and say when it ends. Stripe then sends the same event an immediate cancel does, on that day."""
        key = self._key()
        subscription = self._call(lambda stripe: stripe.Subscription.modify, reference, cancel_at_period_end=True, api_key=key)
        return datetime.fromtimestamp(subscription.cancel_at, timezone.utc).replace(tzinfo=None)

    def cancel(self, reference: str) -> None:
        stripe = _stripe()
        key = self._key()
        try:
            stripe.Subscription.cancel(reference, api_key=key)
        except stripe.InvalidRequestError as error:
            # already gone, or already cancelled, is what was asked for
            if error.code != 'resource_missing' and not self._cancelled(stripe, reference, key):
                raise _refusal(error) from None
        except stripe.StripeError as error:
            raise _refusal(error) from None

    @staticmethod
    def _cancelled(stripe, reference: str, key: str) -> bool:
        """Whether Stripe has this subscription as cancelled already. Asked when a cancel is refused, so a second one, the
        expiry sweep's after the provider's own end, is no failure (code review 2026-12-17)."""
        try:
            return stripe.Subscription.retrieve(reference, api_key=key).status == 'canceled'
        except stripe.StripeError:
            return False

    def billing_portal_url(self, customer: str, return_url: str) -> str:
        key = self._key()
        session = self._call(lambda stripe: stripe.billing_portal.Session.create, customer=customer,
                             return_url=return_url, api_key=key)
        return session.url

    def describe_price(self, price_id: str) -> dict:
        price = self._call(lambda stripe: stripe.Price.retrieve, price_id, api_key=self._key())
        recurring = price.recurring
        return {'amount_minor': price.unit_amount, 'currency': price.currency.lower(),
                'interval': recurring.interval if recurring else None}

    def check_credentials(self, values: dict) -> None:
        self._call(lambda stripe: stripe.Price.list, limit=1, api_key=values.get('secret_key') or '')
