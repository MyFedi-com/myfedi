"""A self-hosted BTCPay Server, through its Greenfield API. Tested against a real server on regtest:
tests/compose.btcpay-regtest.yaml and tests/test_payments_btcpay_regtest.py.

Nothing recurs: a crypto subscription is a period paid for in advance, which the member renews (`prepaid`). There is
nothing to cancel at the provider, and no card to manage. Only a settled invoice grants anything, and its amount is
asked of the server, as the webhook doesn't carry one.

An invoice is in bitcoin at the day's fixed rate (btc_price), and recorded with what was asked; its settlement is
checked against that record.
"""
import hashlib
import hmac
import json
from decimal import Decimal, InvalidOperation

from babel.numbers import format_currency, get_currency_precision

from app.extensions import db
from app.models import utcnow
from app.tables.payments import BtcpayInvoice, Offer
from app.onion import is_onion_request
from app.payments.adapters.base import InvalidWebhook, ProviderError
from app.payments.discounts import discounted
from app.payments.btc_price import btc_text, checkout_rate, sats_for, to_sats
from app.payments.btcpay_client import btcpay_config, btcpay_request, read_rate
from app.payments.events import Paid, Refunded, SubscriptionEnded, SubscriptionStarted
from app.utils import get_setting

INVOICE_MINUTES = 60   # how long the price holds; the server allows for slow confirmation after payment
SIGNATURE_HEADER = 'BTCPay-Sig'
SETTLED, INVALID = 'InvoiceSettled', 'InvoiceInvalid'
REQUIRED_EVENTS = (SETTLED, INVALID)
REQUIRED_PERMISSIONS = ('btcpay.store.cancreateinvoice', 'btcpay.store.canviewinvoices',
                        'btcpay.store.canviewstoresettings')


def _number(value) -> int | None:
    """An id from an invoice's metadata, or None for anything but plain digits."""
    return int(value) if isinstance(value, str) and value.isascii() and value.isdigit() else None


def to_minor(amount: str, currency: str) -> int:
    """'5.00' USD as 500. Raises ValueError for what isn't an amount."""
    try:
        return int((Decimal(amount) * 10 ** get_currency_precision(currency.upper())).to_integral_exact())
    except (InvalidOperation, TypeError) as error:
        raise ValueError('not an amount') from error


def _money(amount_minor: int, currency: str) -> str:
    """An amount in words for the invoice's own page, always in English: it is made before anyone reads it."""
    return format_currency(Decimal(amount_minor) / 10 ** get_currency_precision(currency.upper()), currency.upper(),
                           locale='en')


def _item_description(offer: Offer, discount, price: int, sats: int, rate, credit_minor: int = 0) -> str:
    """'Furcas: $6.66 - code spring $1.33 = $5.33; 0.00008220 BTC at $64,835.70 per BTC, the rate of 2026-11-16'."""
    cost, off = _money(price, offer.currency), ''
    if discount is not None and offer.amount_minor is not None:
        off = f' - code {discount.code} {_money(offer.amount_minor - price - credit_minor, offer.currency)}'
    if credit_minor:
        off += f' - unused time {_money(credit_minor, offer.currency)}'
    if off:
        cost = f'{_money(offer.amount_minor, offer.currency)}{off} = {cost}'
    per_btc = format_currency(rate.rate, offer.currency.upper(), locale='en')
    return f'{offer.title}: {cost}; {btc_text(sats)} BTC at {per_btc} per BTC, the rate of {rate.day:%Y-%m-%d}'


def _paid_in_full(invoice: dict, sats: int) -> bool:
    """The invoice is in bitcoin for exactly the sats this site asked."""
    try:
        return str(invoice.get('currency') or '').upper() == 'BTC' and to_sats(invoice.get('amount')) == sats
    except ValueError:
        return False


def from_minor(amount_minor: int, currency: str) -> str:
    """500 USD cents as '5.00', the way a provider's API takes an amount. The PayPal adapter uses it too."""
    precision = get_currency_precision(currency.upper())
    return f'{Decimal(amount_minor) / 10 ** precision:.{precision}f}'


class BtcpayAdapter:
    """BTCPay Server behind the adapter contract: prepaid periods and one-offs, never a recurring charge."""
    kind = 'btcpay'
    prepaid = True

    def _config(self) -> dict | None:
        """The connection's settings, or None while BTCPay is off."""
        return btcpay_config()

    def available(self) -> bool:
        """Whether it is set up well enough to make an invoice: an address, a store and an API key."""
        config = self._config()
        return bool(config and config.get('url') and config.get('store_id') and config.get('api_key'))

    def on_onion(self) -> bool:
        """Only with an onion address of its own, so that no redirect names a host to the wrong party."""
        config = self._config()
        return bool(config and config.get('onion_url'))

    def _request(self, method: str, config: dict, path: str, **kwargs) -> dict | list:
        """One call to the store's API. Raises ProviderError."""
        return btcpay_request(method, config, path, **kwargs)

    def _configured(self) -> dict:
        """The settings, for a call that cannot do without them. Raises ProviderError when there are none."""
        config = self._config()
        if not config:
            raise ProviderError('BTCPay is not configured')
        return config

    def checkout(self, offer: Offer, user, success_url: str, cancel_url: str, discount=None, credit_minor: int = 0) -> str:
        """Make an invoice in bitcoin at the day's fixed rate, record what was asked, and return its page. Commits. A
        `discount` and a credit must have been reserved for this checkout. The address is built here because the server
        names whichever host it was asked on, and this site may reach it by another name than a member's browser does."""
        config = self._configured()
        metadata = {'offer_id': str(offer.id)}
        if user:
            metadata['user_id'] = str(user.id)
        price = offer.amount_minor
        if discount is not None:
            price = discounted(discount, offer)
            if price is None:
                raise ProviderError('that code does not apply')
        price -= credit_minor
        rate = checkout_rate(utcnow(), offer.currency)
        sats = sats_for(price, offer.currency, rate.rate)
        metadata['itemDesc'] = _item_description(offer, discount, price, sats, rate, credit_minor)
        invoice = self._request('POST', config, '/invoices', json={
            'amount': btc_text(sats), 'currency': 'BTC', 'metadata': metadata,
            'checkout': {'redirectURL': success_url, 'redirectAutomatically': True, 'expirationMinutes': INVOICE_MINUTES}})
        if not isinstance(invoice, dict) or not isinstance(invoice.get('id'), str) or not invoice['id']:
            raise ProviderError('BTCPay made no invoice')
        db.session.add(BtcpayInvoice(invoice_id=invoice['id'], offer_id=offer.id, user_id=user.id if user else None,
                                     expected_minor=price, currency=offer.currency.lower(), sats=sats, rate_day=rate.day,
                                     created_at=utcnow()))
        db.session.commit()
        base = config['onion_url'] if is_onion_request() else config['url']
        return f"{base.rstrip('/')}/i/{invoice['id']}"

    def parse_webhook(self, body: bytes, headers) -> tuple[str, list]:
        """The event's id and neutral events. The body's HMAC and the store are checked before anything in it is used;
        InvalidWebhook if either is wrong. An invoice that turns invalid takes back what it gave."""
        config = self._config() or {}
        secret = config.get('webhook_secret')
        if not secret:
            raise InvalidWebhook('no signing secret')
        expected = 'sha256=' + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, headers.get(SIGNATURE_HEADER) or ''):
            raise InvalidWebhook('not from this server')
        try:
            event = json.loads(body)
        except ValueError:
            raise InvalidWebhook('not json') from None
        if not isinstance(event, dict) or event.get('storeId') != config.get('store_id'):
            raise InvalidWebhook('not for this store')
        invoice_id = event.get('invoiceId')
        # A redelivery has a new deliveryId and keeps the originalDeliveryId
        event_id = event.get('originalDeliveryId') or event.get('deliveryId') or hashlib.sha256(body).hexdigest()
        if not isinstance(invoice_id, str) or not invoice_id or not isinstance(event_id, str):
            return hashlib.sha256(body).hexdigest(), []
        if event.get('type') == SETTLED:
            return event_id, self._settled(config, invoice_id)
        if event.get('type') == INVALID:
            return event_id, [Refunded(reference=invoice_id), SubscriptionEnded(reference=invoice_id)]
        return event_id, []

    def _settled(self, config: dict, invoice_id: str) -> list:
        """What a settled invoice pays for, asked of the server and not taken from the webhook. One this site has on
        record counts only if it is for the sats asked; one without a record is read from its own amount and metadata.
        An amount of -1 is recorded and matches no offer."""
        invoice = self._request('GET', config, f'/invoices/{invoice_id}')
        if invoice.get('status') != 'Settled':
            return []
        asked = db.session.get(BtcpayInvoice, invoice_id)
        if asked is not None:
            user_id, offer_id, currency = asked.user_id, asked.offer_id, asked.currency
            amount_minor = asked.expected_minor if _paid_in_full(invoice, asked.sats) else -1
        else:
            metadata = invoice.get('metadata') if isinstance(invoice.get('metadata'), dict) else {}
            user_id, offer_id = _number(metadata.get('user_id')), _number(metadata.get('offer_id'))
            currency = invoice.get('currency') or ''
            try:
                amount_minor = to_minor(invoice.get('amount'), currency)
            except (ValueError, TypeError):
                amount_minor = -1
        events = [Paid(reference=invoice_id, amount_minor=amount_minor, currency=currency, user_id=user_id, offer_id=offer_id)]
        offer = Offer.query.filter_by(id=offer_id).first() if offer_id else None
        if user_id and offer is not None and offer.kind == 'subscription':
            events.append(SubscriptionStarted(reference=invoice_id, user_id=user_id, offer_id=offer_id))
        return events

    def cancel(self, reference: str) -> None:
        """Nothing recurs, so there's nothing to stop."""

    def cancel_at_period_end(self, reference: str):
        """Refused: a prepaid period just runs out."""
        raise ProviderError('a prepaid period just runs out')

    def billing_portal_url(self, customer: str, return_url: str) -> str:
        """Refused: there is no card to manage."""
        raise ProviderError('no card to manage')

    def describe_price(self, price_id: str) -> dict:
        """Refused: a BTCPay offer sets its own price here."""
        raise ProviderError('an offer here sets its own price')

    def check_credentials(self, values: dict) -> None:
        """Prove `values` before an admin saves them: the key must read invoices and the store's rate, which the daily
        price needs."""
        self._request('GET', values, '/invoices', params={'take': 1})
        read_rate(values, get_setting('payment_currency') or 'usd')
