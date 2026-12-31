"""The Stripe adapter: checkout, webhooks, cancelling and prices. Stripe's API is always patched; webhook signatures are
real.
"""
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import stripe
from cryptography.fernet import Fernet
from flask import current_app

from app import db
from app.models import utcnow
from app.tables.payments import MemberSubscription, Offer, Payment, PaymentProvider, PromoCode
from app.payments.adapters import adapter_for
from app.payments.adapters.base import InvalidWebhook, ProviderError
from app.payments.core import apply_event
from app.payments.credentials import seal
from app.payments.events import (CustomerKnown, Paid, Refunded, RenewalResumed, Renewed, SubscriptionEnded,
                                 SubscriptionStarted)
from tests.factories import make_instance, make_user

SECRET = 'whsec_test'
KEY = 'sk_test_env'


@pytest.fixture
def adapter(app, db_session, monkeypatch):
    monkeypatch.setitem(current_app.config, 'STRIPE_SECRET_KEY', KEY)
    monkeypatch.setitem(current_app.config, 'WEBHOOK_SIGNING_SECRET', SECRET)
    return adapter_for('stripe')


@pytest.fixture
def member(adapter):
    return make_user(make_instance('local.example'), 'member', local=True)


@pytest.fixture
def offer(adapter):
    row = Offer(provider_kind='stripe', kind='subscription', title='Plan', offer_group='tiers',
                provider_price_id='price_1', amount_minor=500, currency='usd')
    db.session.add(row)
    db.session.commit()
    return row


def signed(payload, secret=SECRET):
    """The payload as Stripe would send it: its bytes and a valid signature header."""
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    timestamp = int(time.time())
    signature = hmac.new(secret.encode(), b'%d.%s' % (timestamp, body), hashlib.sha256).hexdigest()
    return body, {'Stripe-Signature': f't={timestamp},v1={signature}'}


def parse(adapter, event_type, obj):
    """What the adapter makes of a signed event about `obj`: the event's id and the neutral events."""
    return adapter.parse_webhook(*signed({'id': 'evt_1', 'type': event_type, 'data': {'object': obj}}))


SESSION = {'id': 'cs_1', 'payment_status': 'paid', 'client_reference_id': '7', 'customer': 'cus_1', 'invoice': 'in_1',
           'payment_intent': None, 'subscription': 'sub_1', 'amount_subtotal': 500, 'currency': 'usd',
           'metadata': {'offer_id': '3'}}
PERIOD_END = 4102444800   # 2100-01-01T00:00:00Z
PERIOD_END_AT = datetime.fromtimestamp(PERIOD_END, timezone.utc).replace(tzinfo=None)


def a_subscription(data):
    """What stripe.Subscription.retrieve gives: a StripeObject, read through to_dict()."""
    return SimpleNamespace(to_dict=lambda: data)


class TestWho:
    def test_the_adapter_is_found_by_kind(self, adapter):
        assert adapter.kind == 'stripe'
        assert adapter_for('nothing') is None


class TestCredentials:
    def test_the_environment_serves_until_something_is_stored(self, adapter):
        assert adapter.available() and adapter._key() == KEY

    def test_nothing_anywhere_means_unavailable(self, adapter, monkeypatch):
        monkeypatch.setitem(current_app.config, 'STRIPE_SECRET_KEY', '')
        assert not adapter.available()
        with pytest.raises(ProviderError):
            adapter._key()

    def stored(self, monkeypatch, enabled=True):
        monkeypatch.setitem(current_app.config, 'PAYMENT_SECRETS_KEY', Fernet.generate_key().decode())
        db.session.add(PaymentProvider(kind='stripe', enabled=enabled,
                                       credentials=seal({'secret_key': 'sk_test_stored', 'webhook_secret': 'whsec_s'})))
        db.session.commit()

    def test_stored_credentials_win(self, adapter, monkeypatch):
        self.stored(monkeypatch)
        assert adapter._key() == 'sk_test_stored'

    def test_a_disabled_provider_is_off(self, adapter, monkeypatch):
        self.stored(monkeypatch, enabled=False)
        assert not adapter.available()

    def test_a_disabled_row_with_nothing_stored_is_off_too(self, adapter):
        db.session.add(PaymentProvider(kind='stripe', enabled=False))
        db.session.commit()
        assert not adapter.available()

    def test_losing_the_key_turns_stripe_off_and_does_not_fall_back(self, adapter, monkeypatch):
        self.stored(monkeypatch)
        monkeypatch.setitem(current_app.config, 'PAYMENT_SECRETS_KEY', '')
        assert not adapter.available()


class TestCheckout:
    def test_a_subscription(self, adapter, member, offer):
        with patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='https://stripe.test/c')) as create:
            url = adapter.checkout(offer, member, 'https://a/ok', 'https://a/no')
        assert url == 'https://stripe.test/c'
        params = create.call_args.kwargs
        assert params['api_key'] == KEY
        assert params['mode'] == 'subscription'
        assert params['client_reference_id'] == str(member.id)
        assert params['line_items'] == [{'price': 'price_1', 'quantity': 1}]
        assert params['metadata'] == params['subscription_data']['metadata'] == {'offer_id': str(offer.id)}
        assert (params['success_url'], params['cancel_url']) == ('https://a/ok', 'https://a/no')

    def test_a_one_off(self, adapter, member, offer):
        offer.kind = 'donation'
        with patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='u')) as create:
            adapter.checkout(offer, member, 'o', 'c')
        assert create.call_args.kwargs['mode'] == 'payment'
        assert 'subscription_data' not in create.call_args.kwargs

    @pytest.mark.parametrize('stored', ['', None], ids=['empty', 'none'])
    def test_a_newcomer_is_known_by_email(self, adapter, member, offer, stored):
        member.stripe_customer_id, member.email = stored, 'who@example.test'
        with patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='u')) as create:
            adapter.checkout(offer, member, 'o', 'c')
        assert create.call_args.kwargs['customer'] is None
        assert create.call_args.kwargs['customer_email'] == 'who@example.test'

    def test_a_returning_donor_is_known_by_customer(self, adapter, member, offer):
        member.stripe_customer_id = 'cus_1'
        with patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='u')) as create:
            adapter.checkout(offer, member, 'o', 'c')
        assert create.call_args.kwargs['customer'] == 'cus_1'
        assert create.call_args.kwargs['customer_email'] is None

    def test_a_guest_names_nobody(self, adapter, offer):
        offer.kind = 'donation'
        with patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='u')) as create:
            adapter.checkout(offer, None, 'o', 'c')
        params = create.call_args.kwargs
        assert 'client_reference_id' not in params and params['customer'] is None and params['customer_email'] is None

    def test_a_refusal_masks_a_key_in_stripe_text(self, adapter, member, offer):
        refusal = stripe.AuthenticationError('Invalid API Key provided: sk_test_env')
        with patch('stripe.checkout.Session.create', side_effect=refusal), pytest.raises(ProviderError) as caught:
            adapter.checkout(offer, member, 'o', 'c')
        assert str(caught.value) == 'Stripe refused: AuthenticationError: Invalid API Key provided: [key]'

    def test_a_refusal_says_what_stripe_refused(self, adapter, member, offer):
        refusal = stripe.InvalidRequestError('Invalid line_items[0]: the product tax code is missing.',
                                             'line_items[0]', code='parameter_invalid',
                                             headers={'request-id': 'req_1'})
        with patch('stripe.checkout.Session.create', side_effect=refusal), pytest.raises(ProviderError) as caught:
            adapter.checkout(offer, member, 'o', 'c')
        assert str(caught.value) == ('Stripe refused: InvalidRequestError (code=parameter_invalid, param=line_items[0], '
                                     'request=req_1): Invalid line_items[0]: the product tax code is missing.')

    @pytest.mark.parametrize('secret', ['sk_live_abc123', 'rk_live_abc', 'pk_test_x', 'whsec_abc', 'sk_live_****1234'])
    def test_every_key_shape_is_masked(self, adapter, member, offer, secret):
        refusal = stripe.InvalidRequestError(f'Bad {secret} here', None)
        with patch('stripe.checkout.Session.create', side_effect=refusal), pytest.raises(ProviderError) as caught:
            adapter.checkout(offer, member, 'o', 'c')
        assert str(caught.value) == 'Stripe refused: InvalidRequestError: Bad [key] here'

    def test_an_email_address_is_masked(self, adapter, member, offer):
        refusal = stripe.InvalidRequestError('Invalid email address: someone@example.com', 'customer_email')
        with patch('stripe.checkout.Session.create', side_effect=refusal), pytest.raises(ProviderError) as caught:
            adapter.checkout(offer, member, 'o', 'c')
        assert str(caught.value) == ('Stripe refused: InvalidRequestError (param=customer_email): '
                                     'Invalid email address: [email]')

    def test_a_long_message_is_cut_after_masking(self, adapter, member, offer):
        refusal = stripe.InvalidRequestError('x' * 295 + ' sk_live_secretvalue', None)
        with patch('stripe.checkout.Session.create', side_effect=refusal), pytest.raises(ProviderError) as caught:
            adapter.checkout(offer, member, 'o', 'c')
        message = str(caught.value).split(': ', 2)[2]
        assert len(message) == 300 and message.endswith('…') and 'sk_' not in message

    def test_a_refusal_without_a_message_names_only_its_kind(self, adapter, member, offer):
        with patch('stripe.checkout.Session.create', side_effect=stripe.APIConnectionError('')), \
                pytest.raises(ProviderError) as caught:
            adapter.checkout(offer, member, 'o', 'c')
        assert str(caught.value) == 'Stripe refused: APIConnectionError'

    def test_the_global_key_is_never_set(self, adapter, member, offer):
        before = stripe.api_key
        with patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='u')):
            adapter.checkout(offer, member, 'o', 'c')
        assert stripe.api_key == before


class TestNobodyIsShortened:
    """A member holding time in the tier's group (a gift, a prepaid period) is first charged when it runs out. That is
    Stripe's trial, which must end at least 48 hours ahead.
    """

    def holding(self, member, offer, days):
        row = MemberSubscription(user_id=member.id, offer_id=offer.id, provider_kind='gift', provider_reference=f'gift:{days}',
                                 status='active', current_period_end=utcnow() + timedelta(days=days))
        db.session.add(row)
        db.session.commit()
        return row

    def params(self, adapter, member, offer):
        with patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='u')) as create:
            adapter.checkout(offer, member, 'o', 'c')
        return create.call_args.kwargs

    def test_the_first_charge_waits_for_what_is_held(self, adapter, member, offer):
        held = self.holding(member, offer, days=20)
        trial_end = self.params(adapter, member, offer)['subscription_data']['trial_end']
        assert trial_end == int(held.current_period_end.replace(tzinfo=timezone.utc).timestamp())

    def test_a_little_left_waits_the_48_hours_stripe_asks_for(self, adapter, member, offer):
        self.holding(member, offer, days=1)
        trial_end = self.params(adapter, member, offer)['subscription_data']['trial_end']
        assert trial_end >= int((utcnow() + timedelta(hours=47, minutes=59)).replace(tzinfo=timezone.utc).timestamp())

    def renewing(self, member, offer, paid):
        row = MemberSubscription(user_id=member.id, offer_id=offer.id, provider_kind='stripe', provider_reference='sub_t',
                                 status='active', renews_at=utcnow() + timedelta(days=20), created_at=utcnow())
        db.session.add(row)
        if paid:
            db.session.add(Payment(user_id=member.id, offer_id=offer.id, provider_kind='stripe', provider_reference='in_p',
                                   amount_minor=500, currency='usd', status='paid', created_at=utcnow()))
        db.session.commit()
        return row

    def test_a_renewal_paid_for_counts(self, adapter, member, offer):
        row = self.renewing(member, offer, paid=True)
        trial_end = self.params(adapter, member, offer)['subscription_data']['trial_end']
        assert trial_end == int(row.renews_at.replace(tzinfo=timezone.utc).timestamp())

    def test_a_free_start_not_yet_paid_counts_for_nothing(self, adapter, member, offer):
        """Otherwise each deferral could stand on the last, and nothing would ever be charged."""
        self.renewing(member, offer, paid=False)
        assert 'trial_end' not in self.params(adapter, member, offer)['subscription_data']

    def test_an_old_payment_does_not_vouch_for_a_new_free_start(self, adapter, member, offer):
        db.session.add(Payment(user_id=member.id, offer_id=offer.id, provider_kind='stripe', provider_reference='in_old',
                               amount_minor=500, currency='usd', status='paid', created_at=utcnow() - timedelta(days=90)))
        db.session.commit()
        self.renewing(member, offer, paid=False)
        assert 'trial_end' not in self.params(adapter, member, offer)['subscription_data']

    def test_nothing_held_is_charged_now(self, adapter, member, offer):
        assert 'trial_end' not in self.params(adapter, member, offer)['subscription_data']

    def test_a_one_off_is_charged_now(self, adapter, member, offer):
        self.holding(member, offer, days=20)
        offer.kind = 'donation'
        db.session.commit()
        assert 'subscription_data' not in self.params(adapter, member, offer)


class TestADiscount:
    """The exact amount off is sent as a one-time coupon, so Stripe charges what PieFed reserved."""

    def test_the_coupon_takes_off_exactly_what_was_reserved(self, adapter, member, offer):
        code = PromoCode(code='spring', kind='percent', percent=20)
        db.session.add(code)
        db.session.commit()
        with patch('stripe.Coupon.create', return_value=SimpleNamespace(id='co_1')) as coupon, \
                patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='u')) as create:
            adapter.checkout(offer, member, 'o', 'c', discount=code)
        coupon.assert_called_once_with(amount_off=100, currency='usd', duration='once', max_redemptions=1, api_key=KEY)
        assert create.call_args.kwargs['discounts'] == [{'coupon': 'co_1'}]

    @pytest.mark.parametrize('percent, off', [(None, 150), (20, 250)], ids=['alone', 'with_a_code'])
    def test_unused_time_on_a_lower_tier_comes_off_in_one_coupon(self, adapter, member, offer, percent, off):
        code = PromoCode(code='spring', kind='percent', percent=percent) if percent else None
        with patch('stripe.Coupon.create', return_value=SimpleNamespace(id='co_1')) as coupon, \
                patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='u')):
            adapter.checkout(offer, member, 'o', 'c', discount=code, credit_minor=150)
        assert coupon.call_args.kwargs['amount_off'] == off

    def test_a_code_that_does_not_apply_is_refused(self, adapter, member, offer):
        code = PromoCode(code='other', kind='percent', percent=20, offer_id=offer.id + 1000)
        with patch('stripe.checkout.Session.create') as create, pytest.raises(ProviderError):
            adapter.checkout(offer, member, 'o', 'c', discount=code)
        assert not create.called

    def test_no_discount_no_coupon(self, adapter, member, offer):
        with patch('stripe.Coupon.create') as coupon, \
                patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='u')) as create:
            adapter.checkout(offer, member, 'o', 'c')
        assert not coupon.called and 'discounts' not in create.call_args.kwargs

    def test_a_discounted_checkout_reports_what_was_charged(self, adapter):
        session = {**SESSION, 'total_details': {'amount_discount': 100}}
        with patch('stripe.Subscription.retrieve', return_value=a_subscription({})):
            paid = parse(adapter, 'checkout.session.completed', session)[1][1]
        assert paid.amount_minor == 400

    def test_a_discounted_invoice_reports_what_was_charged(self, adapter, member, offer):
        member.stripe_customer_id = 'cus_1'
        db.session.commit()
        invoice = {**TestAnInvoice.INVOICE, 'total_discount_amounts': [{'amount': 100}, {'amount': 'x'}, 'odd']}
        assert parse(adapter, 'invoice.paid', invoice)[1][0].amount_minor == 400


class TestSignatures:
    def test_a_good_one_passes(self, adapter):
        assert parse(adapter, 'nothing.we.read', {}) == ('evt_1', [])

    def test_no_signature(self, adapter):
        with pytest.raises(InvalidWebhook):
            adapter.parse_webhook(b'{}', {})

    def test_the_wrong_secret(self, adapter):
        with pytest.raises(InvalidWebhook):
            adapter.parse_webhook(*signed({'id': 'e'}, secret='whsec_other'))

    def test_nonsense_for_a_signature(self, adapter):
        with pytest.raises(InvalidWebhook):
            adapter.parse_webhook(b'{}', {'Stripe-Signature': 'nonsense'})

    def test_a_replay(self, adapter):
        old = int(time.time()) - 3600
        body = b'{"id": "e"}'
        signature = hmac.new(SECRET.encode(), b'%d.%s' % (old, body), hashlib.sha256).hexdigest()
        with pytest.raises(InvalidWebhook):
            adapter.parse_webhook(body, {'Stripe-Signature': f't={old},v1={signature}'})

    @pytest.mark.parametrize('body', [b'not json', b'\xff\xfe'], ids=['not_json', 'not_utf8'])
    def test_a_signed_body_that_is_not_json(self, adapter, body):
        with pytest.raises(InvalidWebhook):
            adapter.parse_webhook(*signed(body))

    def test_no_secret_configured_refuses_everything(self, adapter, monkeypatch):
        monkeypatch.setitem(current_app.config, 'WEBHOOK_SIGNING_SECRET', '')
        with pytest.raises(InvalidWebhook):
            adapter.parse_webhook(*signed({'id': 'e'}))


class TestACompletedCheckout:
    @pytest.fixture(autouse=True)
    def no_period(self):
        """Stripe is asked what a new subscription is paid through; these tests are about the rest."""
        with patch('stripe.Subscription.retrieve', return_value=a_subscription({})) as retrieve:
            yield retrieve

    def test_a_subscription(self, adapter):
        assert parse(adapter, 'checkout.session.completed', SESSION)[1] == [
            CustomerKnown(7, 'cus_1'), Paid('in_1', 500, 'usd', 7, 3), SubscriptionStarted('sub_1', 7, 3)]

    def test_a_delayed_payment_method_that_came_through(self, adapter):
        assert len(parse(adapter, 'checkout.session.async_payment_succeeded', SESSION)[1]) == 3

    def test_a_one_off_is_known_by_its_intent(self, adapter):
        session = {**SESSION, 'invoice': None, 'subscription': None, 'payment_intent': 'pi_1'}
        assert parse(adapter, 'checkout.session.completed', session)[1] == [
            CustomerKnown(7, 'cus_1'), Paid('pi_1', 500, 'usd', 7, 3)]

    def test_with_nothing_else_it_is_known_by_its_session(self, adapter):
        session = {**SESSION, 'invoice': None, 'subscription': None, 'payment_intent': None}
        assert parse(adapter, 'checkout.session.completed', session)[1][1].reference == 'cs_1'

    @pytest.mark.parametrize('status', ['unpaid', None, 7], ids=['unpaid', 'none', 'number'])
    def test_a_payment_not_yet_made_grants_nothing(self, adapter, status):
        assert parse(adapter, 'checkout.session.completed', {**SESSION, 'payment_status': status})[1] == []

    def test_no_customer_says_nothing_about_one(self, adapter):
        events = parse(adapter, 'checkout.session.completed', {**SESSION, 'customer': None})[1]
        assert not any(isinstance(event, CustomerKnown) for event in events)

    def test_a_free_start_records_no_payment(self, adapter):
        events = parse(adapter, 'checkout.session.completed', {**SESSION, 'amount_subtotal': 0,
                                                               'payment_status': 'no_payment_required'})[1]
        assert not any(isinstance(event, Paid) for event in events)
        assert any(isinstance(event, SubscriptionStarted) for event in events)

    @pytest.mark.parametrize('reference', [None, 'abc', '', 7, True, '٣', {}],
                             ids=['none', 'text', 'empty', 'number', 'bool', 'arabic_digit', 'object'])
    def test_a_reference_is_a_whole_number_or_nobody(self, adapter, reference):
        event = parse(adapter, 'checkout.session.completed', {**SESSION, 'client_reference_id': reference})[1][1]
        assert event.user_id == (7 if reference == 7 else None)

    @pytest.mark.parametrize('metadata', [None, {}, {'offer_id': 'x'}, 'x'], ids=['none', 'empty', 'text', 'not_object'])
    def test_no_usable_offer_means_none(self, adapter, metadata):
        assert parse(adapter, 'checkout.session.completed', {**SESSION, 'metadata': metadata})[1][1].offer_id is None


class TestTheFirstPeriod:
    """A new subscription's renewal date comes from Stripe, as a checkout doesn't carry it."""

    def test_the_current_api_keeps_it_on_the_item(self, adapter):
        found = a_subscription({'items': {'data': [{'current_period_end': PERIOD_END}]}})
        with patch('stripe.Subscription.retrieve', return_value=found) as retrieve:
            events = parse(adapter, 'checkout.session.completed', SESSION)[1]
        assert events[-1] == SubscriptionStarted('sub_1', 7, 3, renews_at=PERIOD_END_AT)
        retrieve.assert_called_once_with('sub_1', api_key=KEY)

    def test_an_older_api_keeps_it_on_the_subscription(self, adapter):
        with patch('stripe.Subscription.retrieve', return_value=a_subscription({'current_period_end': PERIOD_END})):
            assert parse(adapter, 'checkout.session.completed', SESSION)[1][-1].renews_at == PERIOD_END_AT

    @pytest.mark.parametrize('data', [{}, {'current_period_end': 'soon'}, {'current_period_end': True},
                                      {'items': {'data': ['x']}}, {'items': {'data': [{'current_period_end': -5}]}}],
                             ids=['none', 'text', 'bool', 'odd_item', 'negative'])
    def test_no_usable_date_starts_it_without_one(self, adapter, data):
        with patch('stripe.Subscription.retrieve', return_value=a_subscription(data)):
            assert parse(adapter, 'checkout.session.completed', SESSION)[1][-1].renews_at is None

    def test_a_one_off_asks_nothing(self, adapter):
        session = {**SESSION, 'subscription': None, 'invoice': None, 'payment_intent': 'pi_1'}
        with patch('stripe.Subscription.retrieve') as retrieve:
            parse(adapter, 'checkout.session.completed', session)
        assert not retrieve.called

    def test_stripe_being_down_is_a_failure_to_retry(self, adapter):
        with patch('stripe.Subscription.retrieve', side_effect=stripe.APIConnectionError('down')), \
                pytest.raises(ProviderError):
            parse(adapter, 'checkout.session.completed', SESSION)


class TestAnInvoice:
    INVOICE = {'id': 'in_2', 'customer': 'cus_1', 'subtotal': 500, 'currency': 'usd',
               'lines': {'data': [{'price': {'id': 'price_1'}}]}}

    def test_a_renewal_finds_its_member_and_offer(self, adapter, member, offer):
        member.stripe_customer_id = 'cus_1'
        db.session.commit()
        assert parse(adapter, 'invoice.paid', self.INVOICE)[1] == [Paid('in_2', 500, 'usd', member.id, offer.id)]

    def test_the_newer_api_keeps_the_price_elsewhere(self, adapter, offer):
        invoice = {**self.INVOICE, 'lines': {'data': [{'pricing': {'price_details': {'price': 'price_1'}}}]}}
        assert parse(adapter, 'invoice.paid', invoice)[1][0].offer_id == offer.id

    @pytest.mark.parametrize('lines', [None, {}, {'data': []}, {'data': ['x']}, {'data': [{'price': {'id': 'gone'}}]}],
                             ids=['none', 'empty', 'no_lines', 'odd_line', 'unknown_price'])
    def test_an_unknown_offer_and_customer_still_record_the_money(self, adapter, lines):
        invoice = {**self.INVOICE, 'customer': None, 'lines': lines}
        assert parse(adapter, 'invoice.paid', invoice)[1] == [Paid('in_2', 500, 'usd', None, None)]

    @pytest.mark.parametrize('field, value', [('subtotal', 0), ('subtotal', None), ('currency', None), ('id', None)],
                             ids=['free', 'no_amount', 'no_currency', 'no_id'])
    def test_no_money_or_no_name_records_nothing(self, adapter, field, value):
        assert parse(adapter, 'invoice.paid', {**self.INVOICE, field: value})[1] == []

    def test_a_subscriptions_invoice_says_what_it_pays_through(self, adapter):
        invoice = {**self.INVOICE, 'parent': {'subscription_details': {'subscription': 'sub_1'}},
                   'lines': {'data': [{'price': {'id': 'price_1'}, 'period': {'end': PERIOD_END}}]}}
        assert parse(adapter, 'invoice.paid', invoice)[1][1:] == [Renewed('sub_1', PERIOD_END_AT)]

    def test_an_older_api_names_the_subscription_on_the_invoice(self, adapter):
        invoice = {**self.INVOICE, 'subscription': 'sub_1', 'lines': {'data': [{'period': {'end': PERIOD_END}}]}}
        assert parse(adapter, 'invoice.paid', invoice)[1][1:] == [Renewed('sub_1', PERIOD_END_AT)]

    @pytest.mark.parametrize('line', [{}, {'period': {}}, {'period': {'end': 'later'}}, {'period': {'end': False}}],
                             ids=['no_period', 'no_end', 'text', 'bool'])
    def test_no_usable_end_says_nothing_about_renewing(self, adapter, line):
        invoice = {**self.INVOICE, 'subscription': 'sub_1', 'lines': {'data': [line]}}
        assert [type(event) for event in parse(adapter, 'invoice.paid', invoice)[1]] == [Paid]

    def test_a_one_off_invoice_says_nothing_about_renewing(self, adapter):
        invoice = {**self.INVOICE, 'lines': {'data': [{'period': {'end': PERIOD_END}}]}}
        assert [type(event) for event in parse(adapter, 'invoice.paid', invoice)[1]] == [Paid]


class TestOtherEvents:
    def test_a_subscription_ending(self, adapter):
        assert parse(adapter, 'customer.subscription.deleted', {'id': 'sub_1'})[1] == [SubscriptionEnded('sub_1')]

    @pytest.mark.parametrize('details, by_member', [
        ({'reason': 'cancellation_requested'}, True), ({'reason': 'payment_failed'}, False),
        ({'reason': 'payment_disputed'}, False), ({'reason': 'canceled_by_retention_policy'}, False),
        ({'reason': None}, False), ({'reason': 7}, False), ('cancellation_requested', False), (None, False)],
        ids=['requested', 'unpaid', 'disputed', 'retention', 'no-reason', 'number', 'text', 'nothing'])
    def test_an_ending_says_whether_it_was_asked_for(self, adapter, details, by_member):
        ending = {'id': 'sub_1', 'cancellation_details': details}
        assert parse(adapter, 'customer.subscription.deleted', ending)[1] == [SubscriptionEnded('sub_1', by_member=by_member)]

    @pytest.mark.parametrize('obj', [{}, {'id': None}, {'id': 7}], ids=['empty', 'none', 'number'])
    def test_an_ending_naming_nothing(self, adapter, obj):
        assert parse(adapter, 'customer.subscription.deleted', obj)[1] == []

    def test_a_whole_refund_names_both_references(self, adapter):
        charge = {'refunded': True, 'invoice': 'in_1', 'payment_intent': 'pi_1'}
        assert parse(adapter, 'charge.refunded', charge)[1] == [Refunded('in_1'), Refunded('pi_1')]

    def test_the_current_api_names_no_invoice_so_stripe_is_asked(self, adapter):
        """A subscription's payment is recorded by invoice, and a charge no longer names its invoice."""
        found = SimpleNamespace(data=[SimpleNamespace(invoice='in_1')])
        with patch('stripe.InvoicePayment.list', return_value=found) as listing:
            events = parse(adapter, 'charge.refunded', {'refunded': True, 'payment_intent': 'pi_1'})[1]
        assert events == [Refunded('in_1'), Refunded('pi_1')]
        listing.assert_called_once_with(payment={'type': 'payment_intent', 'payment_intent': 'pi_1'}, limit=1, api_key=KEY)

    def test_a_one_off_is_known_by_its_intent_and_stripe_is_not_asked(self, adapter):
        db.session.add(Payment(provider_kind='stripe', provider_reference='pi_1', amount_minor=500, currency='usd',
                               status='paid'))
        db.session.commit()
        with patch('stripe.InvoicePayment.list') as listing:
            events = parse(adapter, 'charge.refunded', {'refunded': True, 'payment_intent': 'pi_1'})[1]
        assert events == [Refunded('pi_1')] and not listing.called

    @pytest.mark.parametrize('found', [[], [SimpleNamespace(invoice=None)]], ids=['no_invoice_payment', 'no_invoice'])
    def test_a_payment_with_no_invoice_is_known_by_its_intent(self, adapter, found):
        with patch('stripe.InvoicePayment.list', return_value=SimpleNamespace(data=found)):
            events = parse(adapter, 'charge.refunded', {'refunded': True, 'payment_intent': 'pi_1'})[1]
        assert events == [Refunded('pi_1')]

    def test_stripe_being_down_is_a_failure_to_retry(self, adapter):
        with patch('stripe.InvoicePayment.list', side_effect=stripe.APIConnectionError('down')), \
                pytest.raises(ProviderError):
            parse(adapter, 'charge.refunded', {'refunded': True, 'payment_intent': 'pi_1'})

    def test_a_refund_naming_no_intent_asks_nothing(self, adapter):
        with patch('stripe.InvoicePayment.list') as listing:
            assert parse(adapter, 'charge.refunded', {'refunded': True})[1] == []
        assert not listing.called

    def test_part_of_a_refund_changes_nothing(self, adapter):
        assert parse(adapter, 'charge.refunded', {'refunded': False, 'payment_intent': 'pi_1'})[1] == []


class TestOddShapes:
    @pytest.mark.parametrize('payload', [
        {'id': 'e'}, {'id': 'e', 'type': 'charge.refunded'}, {'id': 'e', 'type': 'charge.refunded', 'data': None},
        {'id': 'e', 'type': 'charge.refunded', 'data': {'object': 'x'}}, {'id': 'e', 'type': 7},
        {'id': 'e', 'type': 'checkout.session.completed', 'data': {}}],
        ids=['no_type', 'no_data', 'null_data', 'object_not_object', 'number_type', 'data_without_object'])
    def test_they_mean_nothing_and_do_not_raise(self, adapter, payload):
        assert adapter.parse_webhook(*signed(payload)) == ('e', [])

    def test_an_event_with_no_id_is_named_by_its_body(self, adapter):
        body, headers = signed({'type': 'nothing'})
        assert adapter.parse_webhook(body, headers)[0] == hashlib.sha256(body).hexdigest()


def resumed(adapter, obj, before):
    """What the adapter makes of an updated subscription; `before` holds the old values of what changed."""
    event = {'id': 'evt_1', 'type': 'customer.subscription.updated', 'data': {'object': obj, 'previous_attributes': before}}
    return adapter.parse_webhook(*signed(event))


class TestARenewalTurnedBackOn:
    """customer.subscription.updated, read from what changed: only a period-end cancel taken back counts."""
    RENEWS = {'id': 'sub_1', 'cancel_at_period_end': False, 'cancel_at': None}

    @pytest.mark.parametrize('before', [{'cancel_at_period_end': True}, {'cancel_at': PERIOD_END},
                                        {'cancel_at_period_end': True, 'cancel_at': PERIOD_END}])
    def test_a_cancel_taken_back(self, adapter, before):
        assert resumed(adapter, self.RENEWS, before) == ('evt_1', [RenewalResumed('sub_1')])

    @pytest.mark.parametrize('obj, before', [
        (RENEWS, {'default_payment_method': 'pm_1'}),
        (RENEWS, {}),
        ({'id': 'sub_1', 'cancel_at_period_end': True, 'cancel_at': PERIOD_END}, {'cancel_at_period_end': False}),
        ({'id': 'sub_1', 'cancel_at_period_end': False, 'cancel_at': PERIOD_END}, {'cancel_at_period_end': True}),
        ({'cancel_at_period_end': False, 'cancel_at': None}, {'cancel_at_period_end': True}),
    ], ids=['another change', 'nothing said', 'set to end', 'still ends then', 'no id'])
    def test_nothing_else(self, adapter, obj, before):
        assert resumed(adapter, obj, before)[1] == []

    def test_no_change_said_at_all(self, adapter):
        assert parse(adapter, 'customer.subscription.updated', self.RENEWS)[1] == []


class TestCancelling:
    def test_it_cancels_with_the_key_it_has(self, adapter):
        with patch('stripe.Subscription.cancel') as cancel:
            adapter.cancel('sub_1')
        cancel.assert_called_once_with('sub_1', api_key=KEY)

    def test_already_gone_is_done(self, adapter):
        gone = stripe.InvalidRequestError('No such subscription', 'id', code='resource_missing')
        with patch('stripe.Subscription.cancel', side_effect=gone):
            adapter.cancel('sub_1')

    def test_another_refusal_is_a_failure(self, adapter):
        refused = stripe.InvalidRequestError('Nope', 'id', code='other')
        with patch('stripe.Subscription.cancel', side_effect=refused), pytest.raises(ProviderError) as caught:
            adapter.cancel('sub_1')
        assert str(caught.value) == 'Stripe refused: InvalidRequestError (code=other, param=id): Nope'

    @pytest.mark.parametrize('status', ['canceled'])
    def test_already_cancelled_is_done(self, adapter, status):
        """The expiry sweep cancels a renewal the organizer reward stopped, which Stripe may have ended itself."""
        refused = stripe.InvalidRequestError('This subscription is canceled', 'id', code='other')
        with patch('stripe.Subscription.cancel', side_effect=refused), \
                patch('stripe.Subscription.retrieve', return_value=SimpleNamespace(status=status)) as retrieve:
            adapter.cancel('sub_1')
        retrieve.assert_called_once_with('sub_1', api_key=KEY)

    def test_a_refusal_of_one_still_running_is_a_failure(self, adapter):
        refused = stripe.InvalidRequestError('Nope', 'id', code='other')
        with patch('stripe.Subscription.cancel', side_effect=refused), \
                patch('stripe.Subscription.retrieve', return_value=SimpleNamespace(status='active')), \
                pytest.raises(ProviderError):
            adapter.cancel('sub_1')

    def test_a_refusal_that_cannot_be_looked_into_is_a_failure(self, adapter):
        refused = stripe.InvalidRequestError('Nope', 'id', code='other')
        with patch('stripe.Subscription.cancel', side_effect=refused), \
                patch('stripe.Subscription.retrieve', side_effect=stripe.APIConnectionError('down')), \
                pytest.raises(ProviderError):
            adapter.cancel('sub_1')

    def test_an_outage_is_a_failure(self, adapter):
        with patch('stripe.Subscription.cancel', side_effect=stripe.APIConnectionError('down')), \
                pytest.raises(ProviderError) as caught:
            adapter.cancel('sub_1')
        assert str(caught.value) == 'Stripe refused: APIConnectionError: down'


class TestTheRest:
    def test_the_billing_portal(self, adapter):
        with patch('stripe.billing_portal.Session.create', return_value=SimpleNamespace(url='https://p')) as create:
            assert adapter.billing_portal_url('cus_1', 'https://back') == 'https://p'
        create.assert_called_once_with(customer='cus_1', return_url='https://back', api_key=KEY)

    def test_a_recurring_price_is_described(self, adapter):
        price = SimpleNamespace(unit_amount=500, currency='USD', recurring=SimpleNamespace(interval='month'))
        with patch('stripe.Price.retrieve', return_value=price):
            assert adapter.describe_price('price_1') == {'amount_minor': 500, 'currency': 'usd', 'interval': 'month'}

    def test_a_one_off_price_is_described(self, adapter):
        price = SimpleNamespace(unit_amount=500, currency='usd', recurring=None)
        with patch('stripe.Price.retrieve', return_value=price):
            assert adapter.describe_price('price_1')['interval'] is None

    def test_good_credentials_pass(self, adapter):
        with patch('stripe.Price.list') as listing:
            adapter.check_credentials({'secret_key': 'sk_test_new'})
        listing.assert_called_once_with(limit=1, api_key='sk_test_new')

    def test_bad_credentials_fail(self, adapter):
        with patch('stripe.Price.list', side_effect=stripe.AuthenticationError('bad')), pytest.raises(ProviderError):
            adapter.check_credentials({})


class TestAFirstChargeThatWaited:
    """From Stripe's signed event on: the plan it was to follow must still be held when the checkout is finished."""

    @pytest.mark.parametrize('cancelled_since', [True, False])
    def test_only_time_still_held_lets_it_start(self, adapter, member, offer, cancelled_since):
        old = MemberSubscription(user_id=member.id, offer_id=offer.id, provider_kind='stripe', provider_reference='sub_old',
                                 status='active', renews_at=utcnow() + timedelta(days=335), created_at=utcnow())
        db.session.add_all([old, Payment(user_id=member.id, offer_id=offer.id, provider_kind='stripe', status='paid',
                                         provider_reference='in_old', amount_minor=500, currency='usd', created_at=utcnow())])
        db.session.commit()
        with patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='https://pay.example/s')) as create:
            adapter.checkout(offer, member, 'https://x.example/ok', 'https://x.example/no')
        trial_end = create.call_args.kwargs['subscription_data']['trial_end']
        if cancelled_since:
            old.ends_at = old.renews_at = utcnow() + timedelta(days=30)
            db.session.commit()
        session = {**SESSION, 'payment_status': 'no_payment_required', 'client_reference_id': str(member.id),
                   'amount_subtotal': 0, 'metadata': {'offer_id': str(offer.id)}, 'subscription': 'sub_new'}
        found = a_subscription({'items': {'data': [{'current_period_end': trial_end}]}})
        with patch('stripe.Subscription.retrieve', return_value=found):
            event_id, events = parse(adapter, 'checkout.session.completed', session)
        with patch('stripe.Subscription.cancel') as cancel:
            apply_event('stripe', event_id, events)
        new = MemberSubscription.query.filter_by(provider_reference='sub_new').one()
        assert (new.status, old.status) == (('mismatch', 'active') if cancelled_since else ('active', 'ended'))
        cancel.assert_called_once_with('sub_new' if cancelled_since else 'sub_old', api_key=KEY)
