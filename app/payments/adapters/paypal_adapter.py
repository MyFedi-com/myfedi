"""PayPal's REST API: Subscriptions v1 for what recurs, Orders v2 for a one-off. Never offered on the onion.

**Tested only against mocks, never against PayPal.** The fields inside a webhook's payload are therefore unconfirmed,
and a payload of another shape grants nothing: run it against the sandbox before anybody is charged.

A subscription starts on its first completed payment, not on being approved: an approval isn't money, and the amount can
only be checked against a payment. One whose first charge waits for time already held starts when it is activated, so
that what it replaces stops renewing before then. A browser coming back from PayPal does nothing: an order is captured
when the webhook says it was approved.
"""
import json
from datetime import datetime, timezone

import httpx

from app.models import utcnow
from app.tables.payments import MemberSubscription, Offer, Payment, PaymentProvider
from app.payments.adapters.base import InvalidWebhook, ProviderError
from app.payments.adapters.btcpay_adapter import from_minor, to_minor
from app.payments.credentials import CredentialsUnavailable, unseal
from app.payments.holding import first_charge_after
from app.payments.events import Paid, Refunded, Renewed, SubscriptionEnded, SubscriptionStarted

LIVE, SANDBOX = 'https://api-m.paypal.com', 'https://api-m.sandbox.paypal.com'
TIMEOUT_SECONDS = 20
APPROVED = 'CHECKOUT.ORDER.APPROVED'
CAPTURED, CAPTURE_REFUNDED, CAPTURE_REVERSED = 'PAYMENT.CAPTURE.COMPLETED', 'PAYMENT.CAPTURE.REFUNDED', 'PAYMENT.CAPTURE.REVERSED'
SALE, SALE_REFUNDED, SALE_REVERSED = 'PAYMENT.SALE.COMPLETED', 'PAYMENT.SALE.REFUNDED', 'PAYMENT.SALE.REVERSED'
# Suspended follows repeated failed payments, and nothing is paid while it lasts. Coming back means subscribing again.
CANCELLED = 'BILLING.SUBSCRIPTION.CANCELLED'
ACTIVATED = 'BILLING.SUBSCRIPTION.ACTIVATED'
ENDED = (CANCELLED, 'BILLING.SUBSCRIPTION.EXPIRED', 'BILLING.SUBSCRIPTION.SUSPENDED')
REQUIRED_EVENTS = (APPROVED, CAPTURED, CAPTURE_REFUNDED, CAPTURE_REVERSED, SALE, SALE_REFUNDED, SALE_REVERSED, ACTIVATED,
                   *ENDED)
_SIGNATURE_HEADERS = {'auth_algo': 'PAYPAL-AUTH-ALGO', 'cert_url': 'PAYPAL-CERT-URL', 'transmission_id': 'PAYPAL-TRANSMISSION-ID',
                      'transmission_sig': 'PAYPAL-TRANSMISSION-SIG', 'transmission_time': 'PAYPAL-TRANSMISSION-TIME'}
_INTERVALS = {'MONTH': 'month', 'YEAR': 'year', 'WEEK': 'week', 'DAY': 'day'}


def _mapping(value, key: str) -> dict:
    """The dict under `key`, or an empty one: a payload of another shape reads as saying nothing."""
    found = value.get(key) if isinstance(value, dict) else None
    return found if isinstance(found, dict) else {}


def _text(value: dict, key: str) -> str:
    """The text under `key`, or '' when it is missing or something else."""
    found = value.get(key)
    return found if isinstance(found, str) else ''


def _custom(offer: Offer, user) -> str:
    """What a checkout carries, so that its payment can be matched: the offer's id and the account's, if there is one.
    """
    return f"{offer.id}:{user.id if user else ''}"


def _parse_custom(custom: str) -> tuple[int | None, int | None]:
    """(offer id, account id) from what was sent at checkout."""
    offer, _, user = custom.partition(':')
    return int(offer) if offer.isascii() and offer.isdigit() else None, int(user) if user.isascii() and user.isdigit() else None


def _approval(answer: dict) -> str:
    """The address where the member approves what was just made. Raises ProviderError if PayPal gave none."""
    link = next((link.get('href') for link in answer.get('links') or [] if isinstance(link, dict) and link.get('rel') == 'approve'), None)
    if not link:
        raise ProviderError('PayPal gave no approval address')
    return link


def _next_billing(subscription: dict) -> datetime | None:
    """A subscription's next billing time, which is what it is paid through, as naive UTC. None if PayPal gave none."""
    return _moment(_text(_mapping(subscription, 'billing_info'), 'next_billing_time'))


def _moment(text: str) -> datetime | None:
    """A naive UTC time from PayPal's ISO 8601 text, or None for anything else, a time without its zone included."""
    try:
        moment = datetime.fromisoformat(text.replace('Z', '+00:00')) if text else None
    except ValueError:
        return None
    if moment is None or moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


class PaypalAdapter:
    """PayPal behind the adapter contract: subscriptions that recur, and one-off orders."""
    kind = 'paypal'
    prepaid = False

    def _config(self) -> dict | None:
        """The settings with the unsealed credentials, or None while PayPal is off, no valid sealing key included."""
        row = PaymentProvider.query.filter_by(kind=self.kind).first()
        if row is None or not row.enabled or not row.credentials:
            return None
        try:
            return {**(row.settings or {}), **unseal(row.credentials)}
        except CredentialsUnavailable:
            return None

    def available(self) -> bool:
        """Whether it is set up well enough to be called: a client id and secret."""
        config = self._config()
        return bool(config and config.get('client_id') and config.get('client_secret'))

    def on_onion(self) -> bool:
        """Never offered there: a checkout's return address would tell PayPal of the onion."""
        return False

    def _configured(self) -> dict:
        """The settings, for a call that cannot do without them. Raises ProviderError when there are none."""
        config = self._config()
        if not config:
            raise ProviderError('PayPal is not configured')
        return config

    @staticmethod
    def _base(config: dict) -> str:
        """The API's address: the sandbox's where the settings say so."""
        return SANDBOX if config.get('sandbox') else LIVE

    def _token(self, config: dict) -> str:
        """A new access token, which every call asks for. Raises ProviderError if the credentials are refused."""
        try:
            response = httpx.post(f'{self._base(config)}/v1/oauth2/token', data={'grant_type': 'client_credentials'},
                                  auth=(config.get('client_id', ''), config.get('client_secret', '')), timeout=TIMEOUT_SECONDS)
        except httpx.HTTPError as error:
            raise ProviderError(f'PayPal unreachable: {type(error).__name__}') from None
        if response.status_code != 200:
            raise ProviderError(f'PayPal refused: {response.status_code}')
        try:
            return response.json()['access_token']
        except (ValueError, KeyError, TypeError):
            raise ProviderError('PayPal answered with something else') from None

    def _send(self, method: str, config: dict, path: str, **kwargs) -> httpx.Response:
        """One authorized call, whatever its status: for a caller that takes some refusals as success."""
        token = self._token(config)
        headers = {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', **kwargs.pop('headers', {})}
        try:
            return httpx.request(method, f'{self._base(config)}{path}', headers=headers, timeout=TIMEOUT_SECONDS, **kwargs)
        except httpx.HTTPError as error:
            raise ProviderError(f'PayPal unreachable: {type(error).__name__}') from None

    def _request(self, method: str, config: dict, path: str, **kwargs) -> dict:
        """One authorized call whose answer must be a success with a JSON object. Raises ProviderError otherwise."""
        response = self._send(method, config, path, **kwargs)
        if response.status_code not in (200, 201):
            raise ProviderError(f'PayPal refused: {response.status_code}')
        try:
            answer = response.json()
        except ValueError:
            raise ProviderError('PayPal answered with something else') from None
        if not isinstance(answer, dict):
            raise ProviderError('PayPal answered with something else')
        return answer

    def checkout(self, offer: Offer, user, success_url: str, cancel_url: str, discount=None, credit_minor: int = 0) -> str:
        """Make a subscription or an order for `offer`, and return its approval page. A subscription's first charge
        waits until what the member already holds runs out. Refuses a discount or a credit: PayPal has no coupons for
        its subscriptions."""
        if discount is not None or credit_minor:
            raise ProviderError('PayPal takes no codes')
        config = self._configured()
        context = {'return_url': success_url, 'cancel_url': cancel_url, 'shipping_preference': 'NO_SHIPPING'}
        if offer.kind == 'subscription':
            body = {'plan_id': offer.provider_price_id, 'custom_id': _custom(offer, user),
                    'application_context': {**context, 'user_action': 'SUBSCRIBE_NOW'}}
            after = first_charge_after(user, offer)
            if after is not None:
                body['start_time'] = after.strftime('%Y-%m-%dT%H:%M:%SZ')
            return _approval(self._request('POST', config, '/v1/billing/subscriptions', json=body))
        return _approval(self._request('POST', config, '/v2/checkout/orders', json={
            'intent': 'CAPTURE', 'application_context': {**context, 'user_action': 'PAY_NOW'},
            'purchase_units': [{'custom_id': _custom(offer, user), 'amount': {
                'currency_code': offer.currency.upper(), 'value': from_minor(offer.amount_minor, offer.currency)}}]}))

    def parse_webhook(self, body: bytes, headers) -> tuple[str, list]:
        """The event's id and neutral events, once PayPal itself has confirmed the signature. Raises InvalidWebhook for
        one it does not confirm, and ProviderError when it cannot be asked."""
        config = self._config() or {}
        if not config.get('webhook_id'):
            raise InvalidWebhook('no webhook id')
        signature = {name: headers.get(header) for name, header in _SIGNATURE_HEADERS.items()}
        if not all(signature.values()):
            raise InvalidWebhook('unsigned')
        try:
            text = body.decode('utf-8')
            event = json.loads(text)
        except ValueError:
            raise InvalidWebhook('not json') from None
        if not isinstance(event, dict) or not _text(event, 'id'):
            raise InvalidWebhook('not an event')
        # The event goes back exactly as it came: a reserialised one fails the check
        content = json.dumps({**signature, 'webhook_id': config['webhook_id']})[:-1] + ', "webhook_event": ' + text + '}'
        answer = self._request('POST', config, '/v1/notifications/verify-webhook-signature', content=content)
        if answer.get('verification_status') != 'SUCCESS':
            raise InvalidWebhook('not from PayPal')
        return event['id'], self._events(config, _text(event, 'event_type'), _mapping(event, 'resource'))

    def _events(self, config: dict, kind: str, resource: dict) -> list:
        """What one verified event means here. Anything not known means nothing."""
        if kind == APPROVED:
            return self._capture(config, _text(resource, 'id'))
        if kind == CAPTURED:
            return self._capture_paid(resource)
        if kind == SALE:
            return self._sale_paid(config, resource)
        if kind in (CAPTURE_REFUNDED, CAPTURE_REVERSED):
            up = next((link.get('href') for link in resource.get('links') or []
                       if isinstance(link, dict) and link.get('rel') == 'up'), '')
            amount = _mapping(resource, 'amount')
            return self._refund(up.rsplit('/', 1)[-1] if isinstance(up, str) else '', _text(amount, 'value'), _text(amount, 'currency_code'))
        if kind in (SALE_REFUNDED, SALE_REVERSED):
            amount = _mapping(resource, 'amount')
            return self._refund(_text(resource, 'sale_id') or _text(resource, 'id'), _text(amount, 'total'), _text(amount, 'currency'))
        if kind == ACTIVATED:
            return self._activated(resource)
        if kind in ENDED and _text(resource, 'id'):
            return [SubscriptionEnded(reference=resource['id'], by_member=kind == CANCELLED)]
        return []

    @staticmethod
    def _activated(subscription: dict) -> list:
        """A subscription whose first charge is still to come has started, unpaid. Any other starts with its payment."""
        reference, starts = _text(subscription, 'id'), _moment(_text(subscription, 'start_time'))
        if not reference or starts is None or starts <= utcnow():
            return []
        offer_id, user_id = _parse_custom(_text(subscription, 'custom_id'))
        return [SubscriptionStarted(reference=reference, user_id=user_id, offer_id=offer_id, renews_at=starts)]

    def _capture(self, config: dict, order_id: str) -> list:
        """What follows is PAYMENT.CAPTURE.COMPLETED, which is what counts. Already captured is what was asked for."""
        if not order_id:
            return []
        response = self._send('POST', config, f'/v2/checkout/orders/{order_id}/capture', content='{}',
                              headers={'PayPal-Request-Id': order_id})
        if response.status_code not in (200, 201) and 'ORDER_ALREADY_CAPTURED' not in response.text:
            raise ProviderError(f'PayPal refused: {response.status_code}')
        return []

    @staticmethod
    def _capture_paid(resource: dict) -> list:
        """A one-off's payment, or nothing where the payload lacks its id or a readable amount."""
        amount, reference = _mapping(resource, 'amount'), _text(resource, 'id')
        offer_id, user_id = _parse_custom(_text(resource, 'custom_id'))
        try:
            minor = to_minor(_text(amount, 'value'), _text(amount, 'currency_code'))
        except ValueError:
            return []
        return [Paid(reference=reference, amount_minor=minor, currency=_text(amount, 'currency_code'), user_id=user_id,
                     offer_id=offer_id)] if reference else []

    def _sale_paid(self, config: dict, resource: dict) -> list:
        """A subscription's payment, the first of which starts it. A later one must not start it again: that would end
        whatever else the member has moved to in its group."""
        amount, reference = _mapping(resource, 'amount'), _text(resource, 'id')
        subscription = _text(resource, 'billing_agreement_id')
        if not reference or not subscription:
            return []
        details = self._request('GET', config, f'/v1/billing/subscriptions/{subscription}')
        custom = _text(resource, 'custom') or _text(resource, 'custom_id') or _text(details, 'custom_id')
        offer_id, user_id = _parse_custom(custom)
        try:
            minor = to_minor(_text(amount, 'total'), _text(amount, 'currency'))
        except ValueError:
            return []
        events = [Paid(reference=reference, amount_minor=minor, currency=_text(amount, 'currency'), user_id=user_id, offer_id=offer_id)]
        if not MemberSubscription.query.filter_by(provider_kind=self.kind, provider_reference=subscription).first():
            events.append(SubscriptionStarted(reference=subscription, user_id=user_id, offer_id=offer_id))
        paid_through = _next_billing(details)
        if paid_through:
            events.append(Renewed(reference=subscription, paid_through=paid_through))
        return events

    def _refund(self, reference: str, value: str, currency: str) -> list:
        """A whole refund only: part of one leaves the payment standing, as for Stripe."""
        payment = Payment.query.filter_by(provider_kind=self.kind, provider_reference=reference).first() if reference else None
        if payment is None:
            return []
        try:
            refunded = abs(to_minor(value, currency))
        except ValueError:
            return []
        return [Refunded(reference=reference)] if refunded == payment.amount_minor else []

    def cancel(self, reference: str) -> None:
        """Stop charging at once. A subscription that is gone or already cancelled counts as done."""
        config = self._configured()
        response = self._send('POST', config, f'/v1/billing/subscriptions/{reference}/cancel', content='{"reason": "Cancelled by the member"}')
        if response.status_code not in (200, 204, 404, 422):
            raise ProviderError(f'PayPal refused: {response.status_code}')

    def cancel_at_period_end(self, reference: str) -> datetime:
        """PayPal has no such thing: cancelling is at once. What's been paid for runs to the next billing date, which is
        read first, and our own record of it is what `core` keeps to (MemberSubscription.ends_at)."""
        config = self._configured()
        ends = _next_billing(self._request('GET', config, f'/v1/billing/subscriptions/{reference}'))
        if ends is None:
            raise ProviderError('PayPal gave no billing date')
        self.cancel(reference)
        return ends

    def billing_portal_url(self, customer: str, return_url: str) -> str:
        """Refused: a member manages their card at PayPal."""
        raise ProviderError('a member manages their card at PayPal')

    def describe_price(self, plan_id: str) -> dict:
        """Refuses a plan whose first payment wouldn't be its price, as every such payment would be recorded as a mismatch."""
        plan = self._request('GET', self._configured(), f'/v1/billing/plans/{plan_id}')
        cycles = [cycle for cycle in plan.get('billing_cycles') or [] if isinstance(cycle, dict)]
        regular = [cycle for cycle in cycles if cycle.get('tenure_type') == 'REGULAR']
        fee = _mapping(_mapping(plan, 'payment_preferences'), 'setup_fee')
        taxes = _mapping(plan, 'taxes')
        if len(regular) != 1 or len(cycles) != 1 or float(fee.get('value') or 0) or (float(taxes.get('percentage') or 0) and not taxes.get('inclusive')):
            raise ProviderError('a plan with a trial, a setup fee or added tax')
        frequency, price = _mapping(regular[0], 'frequency'), _mapping(_mapping(regular[0], 'pricing_scheme'), 'fixed_price')
        interval = _INTERVALS.get(_text(frequency, 'interval_unit'))
        if interval is None or frequency.get('interval_count', 1) != 1:
            raise ProviderError('a period this site cannot name')
        try:
            minor = to_minor(_text(price, 'value'), _text(price, 'currency_code'))
        except ValueError:
            raise ProviderError('no price') from None
        return {'amount_minor': minor, 'currency': _text(price, 'currency_code').lower(), 'interval': interval}

    def check_credentials(self, values: dict) -> None:
        """Prove `values` before an admin saves them, by asking for a token."""
        self._token(values)
