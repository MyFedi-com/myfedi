"""Moving between tiers. Up: the new tier starts and is charged at once, unused paid time on the old one comes off its
first payment, and free time ends. Down: the new tier is first charged when the old one's time runs out. Time on the
same tier carries over.
"""
import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
import respx
from bs4 import BeautifulSoup
from cryptography.fernet import Fernet
from flask import current_app, g, session as flask_session
from flask_wtf.csrf import generate_csrf

from app import db
from app.models import Notification, Site, utcnow
from app.tables.payments import BtcDailyRate, MemberSubscription, Offer, Payment, PaymentProvider, PromoCode, \
    PromoCodeUse, TierCredit
from app.payments.core import apply_event, cancel_subscription, end_expired_prepaid, end_refunded, end_subscriptions_of, \
    remind_expiring_prepaid
from app.payments.credentials import seal
from app.payments.credits import SMALLEST_CHARGE, TierMove, move_to, reserve_credit, settle_credit
from app.payments.discounts import reserve
from app.payments.ending import months_after
from app.payments.events import Paid, Refunded, SubscriptionEnded, SubscriptionStarted
from app.payments.gifts import start_gift
from app.payments.holding import first_charge_after, held_until, starts_after
from app.payments.offers import offers_changed
from app.payments.refunds import SUBTYPE, refund_due
from app.payments.tiers import higher, lower
from tests.factories import make_admin, make_user
from tests.test_modern_ui import configure

URL = 'https://pay.example'
INVOICES = f'{URL}/api/v1/stores/store1/invoices'


def an_offer(name, amount, interval, provider='stripe', **values):
    """An offer in the one group: 'One, year (stripe)'."""
    return Offer(**{'provider_kind': provider, 'kind': 'subscription', 'title': f'{name}, {interval} ({provider})',
                    'offer_group': 'tiers', 'provider_price_id': f'{name}-{interval}', 'amount_minor': amount,
                    'currency': 'usd', 'interval': interval, **values})


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    """Three tiers, by the month and the year, by card and in bitcoin, with PayPal for the highest; a member who holds
    nothing, and the admin who is told of refunds."""
    monkeypatch.setitem(current_app.config, 'PAYMENT_SECRETS_KEY', Fernet.generate_key().decode())
    monkeypatch.setitem(current_app.config, 'STRIPE_SECRET_KEY', 'sk_test')
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    db.session.add(PaymentProvider(kind='btcpay', enabled=True, credentials=seal({'api_key': 'k', 'webhook_secret': 's'}),
                                   settings={'url': URL, 'store_id': 'store1'}))
    db.session.add(BtcDailyRate(day=utcnow().date() - timedelta(days=1), currency='usd', rate=Decimal('50000'),
                                fixed_at=utcnow()))
    prices = {'one': ('One', 200, 1800), 'two': ('Two', 1500, 13500), 'three': ('Three', 10000, 90000)}
    offers = {}
    for key, (name, month, year) in prices.items():
        for provider, short in (('stripe', ''), ('btcpay', '_btc')):
            offers[f'{key}_month{short}'] = an_offer(name, month, 'month', provider)
            offers[f'{key}_year{short}'] = an_offer(name, year, 'year', provider)
    offers['three_paypal'] = an_offer('Three', 10000, 'month', 'paypal')
    db.session.add_all(offers.values())
    member = make_user(api_baseline.instance_local, 'member', local=True)
    admin = make_admin(make_user(api_baseline.instance_local, 'treasurer', local=True))
    db.session.commit()
    g.admin_ids = [admin.id]
    offers_changed()
    yield SimpleNamespace(app=app, client=app.test_client(), member=member, admin=admin, **offers)
    offers_changed()


@pytest.fixture(autouse=True)
def cancelled():
    """Stands in for the task that cancels at the provider."""
    with patch('app.payments.core.cancel_at_provider') as cancel:
        yield cancel


def holds(env, offer, days_left, reference='old', paid=True, **values):
    """Give the member `offer`, its current period running out in `days_left`, paid for unless told otherwise."""
    end = utcnow() + timedelta(days=days_left)
    prepaid = offer.provider_kind == 'btcpay' or values.get('provider_kind') in ('gift', 'reward')
    row = MemberSubscription(**{'user_id': env.member.id, 'offer_id': offer.id, 'provider_kind': offer.provider_kind,
                                'provider_reference': reference, 'status': 'active',
                                'created_at': utcnow() - timedelta(days=400),
                                'current_period_end' if prepaid else 'renews_at': end, **values})
    db.session.add(row)
    if paid:
        db.session.add(Payment(user_id=env.member.id, offer_id=offer.id, provider_kind=offer.provider_kind,
                               provider_reference=reference, amount_minor=offer.amount_minor, currency=offer.currency,
                               status='paid', created_at=utcnow() - timedelta(days=5)))
    db.session.commit()
    return row


def buys(env, offer, amount=None, reference='new', renews_at=None):
    """The provider's events for a paid checkout: `amount` None for one whose first charge waits."""
    paid_as = reference if offer.provider_kind == 'btcpay' else f'in_{reference}'   # one invoice is both, in bitcoin
    events = [] if amount is None else [Paid(paid_as, amount, 'usd', env.member.id, offer.id)]
    apply_event(offer.provider_kind, f'evt_{reference}',
                [*events, SubscriptionStarted(reference, env.member.id, offer.id, renews_at=renews_at)])
    return MemberSubscription.query.filter_by(provider_reference=reference).one()


def refunds_told(env):
    """What the admin was told to refund, as amounts."""
    return [note.targets['amount_minor'] for note in Notification.query.filter_by(subtype=SUBTYPE, user_id=env.admin.id)
            .order_by(Notification.id)]


class TestWhichTierIsHigher:
    def test_by_what_they_cost_a_month(self, env):
        assert higher(env.three_month, env.one_year) and lower(env.one_year, env.three_month)
        assert not higher(env.one_month, env.three_year) and not lower(env.three_month, env.one_month)

    @pytest.mark.parametrize('other', ['two_year', 'two_month_btc'])
    def test_another_period_or_provider_is_the_same_tier(self, env, other):
        assert not higher(getattr(env, other), env.two_month) and not lower(getattr(env, other), env.two_month)

    def test_a_cheap_year_does_not_make_a_tier_lower(self, env):
        """One costs $18 a month here, and Two $11.25 a month by the year but $20 by the month."""
        env.one_month.amount_minor, env.one_month_btc.amount_minor, env.two_month.amount_minor = 1800, 1800, 2000
        db.session.commit()
        assert higher(env.two_year, env.one_month)

    def test_an_offer_taken_down_is_judged_by_its_own_price(self, env):
        old = an_offer('Old', 12000, 'year', active=False)
        db.session.add(old)
        db.session.commit()
        assert higher(env.two_month, old) and higher(old, env.one_month)

    @pytest.mark.parametrize('values', [{'amount_minor': None}, {'interval': 'week'}], ids=['no_price', 'weekly'])
    def test_with_nothing_to_compare_it_is_the_same(self, env, values):
        odd = an_offer('Odd', **{'amount': 5, 'interval': 'month'})
        for name, value in values.items():
            setattr(odd, name, value)
        assert not higher(env.three_month, odd) and not lower(env.one_month, odd)

    def test_nor_with_no_offer(self, env):
        assert not higher(env.three_month, None) and not lower(env.three_month, None)

    def test_another_currency_is_never_given_free(self, env):
        euro = an_offer('Euro', 100, 'month', currency='eur')
        db.session.add(euro)
        db.session.commit()
        assert higher(env.three_month, euro) and higher(euro, env.three_month)
        assert not lower(euro, env.three_month)


class TestMovingUp:
    def test_it_is_charged_at_once_less_the_unused_time(self, env, cancelled):
        """$18 a year with eleven months left takes about $16.50 off, where it once gave Tier Three free for them."""
        old = holds(env, env.one_year, 335)
        assert first_charge_after(env.member, env.three_month) is None
        move = reserve_credit(env.member, env.three_month, 10000)
        assert 1640 < move.credit_minor < 1660 and move.refunds == () and move.waits_for is None
        new = buys(env, env.three_month, 10000 - move.credit_minor)
        assert new.status == 'active' and old.status == 'ended' and old.cancelled_at is not None
        assert Payment.query.filter_by(provider_reference='in_new').one().status == 'paid'
        cancelled.assert_called_once_with('stripe', 'old')
        assert refunds_told(env) == []
        assert TierCredit.query.one().subscription_id == new.id

    def test_a_paid_month_is_credited_too(self, env):
        holds(env, env.one_month, 15)
        assert 90 < move_to(env.member, env.three_month, 10000).credit_minor < 110

    def test_a_first_charge_not_yet_made_is_worth_nothing(self, env):
        holds(env, env.one_month, 15, paid=False)
        assert move_to(env.member, env.three_month, 10000) == TierMove()

    def test_a_credit_names_only_payments_in_its_currency(self, env):
        holds(env, env.one_month_btc, 15, reference='first', status='ended')
        holds(env, env.one_month_btc, 45, reference='second')
        euros = Payment.query.filter_by(provider_reference='first').one()
        euros.currency = 'eur'
        db.session.commit()
        move = reserve_credit(env.member, env.three_month, 10000)
        up = buys(env, env.three_month, 10000 - move.credit_minor, 'up')
        sources = TierCredit.query.filter_by(subscription_id=up.id).one().sources
        assert str(euros.id) not in sources and sum(sources.values()) == move.credit_minor
        assert refunds_told(env) == [minor for minor, _unit in move.refunds] and len(move.refunds) == 1

    def test_nor_is_a_subscription_with_no_dates(self, env):
        holds(env, env.one_month, 15, renews_at=None)
        assert move_to(env.member, env.three_month, 10000) == TierMove()

    def test_a_cancelled_year_counts_only_what_was_not_refunded(self, env):
        holds(env, env.one_year, 335, ends_at=utcnow() + timedelta(days=20))
        assert 90 < move_to(env.member, env.three_month, 10000).credit_minor < 105

    def test_what_is_over_the_price_is_refunded_by_hand(self, env):
        """Two's year is worth about $124, over Three's $100 a month, and Stripe must have something to charge."""
        holds(env, env.two_year, 335)
        move = reserve_credit(env.member, env.three_month, 10000)
        assert move.credit_minor == 10000 - SMALLEST_CHARGE['usd']
        ((over, currency),) = move.refunds
        assert 2400 < over < 2460 and currency == 'usd'
        buys(env, env.three_month, SMALLEST_CHARGE['usd'])
        (told,) = refunds_told(env)
        assert over - 1 <= told <= over
        assert Notification.query.filter_by(subtype=SUBTYPE).one().title.startswith('Moved to a higher tier: refund $24')

    def test_paypal_charges_in_full_and_the_time_is_refunded_by_hand(self, env):
        holds(env, env.one_year, 335)
        move = reserve_credit(env.member, env.three_paypal, 10000)
        assert move.credit_minor == 0 and TierCredit.query.count() == 0
        buys(env, env.three_paypal, 10000)
        ((expected, _currency),) = move.refunds
        (told,) = refunds_told(env)
        assert expected - 1 <= told <= expected

    def test_time_in_another_currency_is_refunded_in_it(self, env):
        euro = an_offer('Euro', 1200, 'year', currency='eur')
        db.session.add(euro)
        db.session.commit()
        holds(env, euro, 200)
        move = move_to(env.member, env.three_month, 10000)
        assert move.credit_minor == 0 and [currency for _minor, currency in move.refunds] == ['eur']

    @pytest.mark.parametrize('values', [{'currency': 'nok'}, {'amount_minor': None}], ids=['currency', 'price'])
    def test_no_credit_against_a_price_that_cannot_take_one(self, env, values):
        holds(env, env.one_year, 335)
        odd = an_offer('Odd', 10000, 'month', **{key: value for key, value in values.items() if key == 'currency'})
        db.session.add(odd)
        db.session.commit()
        assert move_to(env.member, odd, None if 'amount_minor' in values else 10000).credit_minor == 0

    def test_free_time_ends_and_is_worth_nothing(self, env):
        gift = holds(env, env.one_month, 25, reference='gift:1', paid=False, provider_kind='gift')
        assert first_charge_after(env.member, env.three_month) is None
        assert move_to(env.member, env.three_month, 10000) == TierMove(gives_up=env.one_month.title)
        buys(env, env.three_month, 10000)
        assert gift.status == 'ended' and refunds_told(env) == []

    def test_each_stacked_period_is_worth_its_own_payment(self, env):
        """Two paid bitcoin months with a gift between them: the gift adds nothing, and the first month's row, ended
        when the second was bought, still counts."""
        holds(env, env.one_month_btc, 15, reference='first', status='ended')
        holds(env, env.one_month, 45, reference='gift:1', paid=False, provider_kind='gift', status='ended')
        holds(env, env.one_month_btc, 75, reference='second')
        assert 295 <= move_to(env.member, env.three_month_btc, 10000).credit_minor <= 300

    def test_a_card_year_that_a_bitcoin_one_followed_counts_too(self, env):
        card = holds(env, env.two_year, 265, created_at=utcnow() - timedelta(days=100))
        alone = move_to(env.member, env.three_year, 90000).credit_minor
        buys(env, env.two_year_btc, 13500)
        move = reserve_credit(env.member, env.three_year, 90000)
        assert abs(move.credit_minor - (alone + 13500)) <= 2 and not move.refunds
        up = buys(env, env.three_year, 90000 - move.credit_minor, 'up')
        sources = TierCredit.query.filter_by(subscription_id=up.id).one().sources
        assert sum(sources.values()) == move.credit_minor and len(sources) == 2
        assert card.ends_at <= utcnow() and refunds_told(env) == []

    def test_time_once_credited_is_never_credited_again(self, env):
        holds(env, env.one_month_btc, 15, reference='first', status='ended')
        holds(env, env.one_month_btc, 45, reference='second')
        move = reserve_credit(env.member, env.two_month_btc, 1500)
        buys(env, env.two_month_btc, 1500 - move.credit_minor, 'two')
        credit = move_to(env.member, env.three_month_btc, 10000).credit_minor
        assert 1490 <= credit <= 1500   # Two's month, what the credit paid of it included, and nothing of One

    def test_the_new_tier_is_worth_its_credit_when_cancelled(self, env):
        holds(env, env.two_year, 335)
        move = reserve_credit(env.member, env.three_year, 90000)
        now = utcnow()
        row = buys(env, env.three_year, 90000 - move.credit_minor, renews_at=months_after(now, 12))
        row.ends_at = months_after(now, 6)
        assert 44000 < refund_due(row, env.three_year).amount_minor < 46000

    def test_with_time_left_on_the_same_tier_too_the_charge_waits_and_the_credit_is_refunded(self, env):
        ending = holds(env, env.three_month, 10, reference='three', ends_at=utcnow() + timedelta(days=10))
        holds(env, env.one_year, 335)
        move = move_to(env.member, env.three_month, 10000)
        assert first_charge_after(env.member, env.three_month) == ending.ends_at
        assert move.credit_minor == 0 and len(move.refunds) == 1


class TestTheReservedCredit:
    def test_an_earlier_page_can_still_be_paid(self, env):
        holds(env, env.one_year, 335)
        first = reserve_credit(env.member, env.three_month, 10000)
        TierCredit.query.one().expected_minor -= 1   # opened when a cent more was left
        db.session.commit()
        reserve_credit(env.member, env.three_month, 10000)
        assert TierCredit.query.count() == 2
        assert buys(env, env.three_month, 10000 - first.credit_minor - 1).status == 'active'
        assert TierCredit.query.count() == 1

    def test_the_same_credit_is_reserved_once(self, env):
        holds(env, env.one_year, 335)
        with patch('app.payments.credits.utcnow', return_value=utcnow()):
            reserve_credit(env.member, env.three_month, 10000)
            reserve_credit(env.member, env.three_month, 10000)
        assert TierCredit.query.count() == 1

    def test_two_events_about_one_reduced_payment_agree(self, env):
        """Stripe may report the invoice before the checkout; the second must not call it a mismatch."""
        holds(env, env.one_year, 335)
        amount = 10000 - reserve_credit(env.member, env.three_month, 10000).credit_minor
        apply_event('stripe', 'evt_invoice', [Paid('in_new', amount, 'usd', env.member.id, env.three_month.id)])
        assert buys(env, env.three_month, amount).status == 'active'

    def test_an_amount_nobody_reserved_is_a_mismatch(self, env):
        holds(env, env.one_year, 335)
        reserve_credit(env.member, env.three_month, 10000)
        assert buys(env, env.three_month, 5).status == 'mismatch'
        assert not settle_credit(None, env.three_month, 5, 1)

    def test_a_discount_code_comes_off_as_well(self, env):
        holds(env, env.one_year, 335)
        code = PromoCode(code='spring', kind='percent', percent=20)
        db.session.add(code)
        db.session.commit()
        use = reserve(env.member, code, env.three_month)
        move = reserve_credit(env.member, env.three_month, use.expected_minor, use)
        assert buys(env, env.three_month, 8000 - move.credit_minor).status == 'active'
        assert PromoCodeUse.query.one().payment_id == Payment.query.filter_by(provider_reference='in_new').one().id

    def test_cancelling_the_old_plan_forgets_it(self, env):
        """Its refund is told then, so an open checkout must not take the same time off as well."""
        row = holds(env, env.one_year, 335)
        reserve_credit(env.member, env.three_month, 10000)
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel'):
            cancel_subscription(row)
        assert TierCredit.query.count() == 0

    def test_deleting_the_account_forgets_it(self, env):
        holds(env, env.one_year, 335)
        reserve_credit(env.member, env.three_month, 10000)
        end_subscriptions_of(env.member)
        assert TierCredit.query.count() == 0

    @pytest.mark.parametrize('guest', [True, False], ids=['guest', 'one_off'])
    def test_a_guest_or_a_one_off_moves_nothing(self, env, guest):
        tip = an_offer('Tip', 500, None, kind='donation')
        assert move_to(None if guest else env.member, env.three_month if guest else tip, 500) == TierMove()


class TestMovingDown:
    def test_the_higher_tier_runs_on_and_then_ends(self, env, cancelled):
        old = holds(env, env.three_year, 335)
        paid_until = old.renews_at
        assert first_charge_after(env.member, env.two_year) == paid_until
        move = move_to(env.member, env.two_year, 13500)
        assert (move.waits_for, move.waits_until, move.waits_paid_yearly) == (env.three_year.title, paid_until, True)
        assert move.credit_minor == 0 and move.refunds == ()
        new = buys(env, env.two_year, renews_at=paid_until)
        assert old.status == new.status == 'active' and old.ends_at == paid_until and old.cancelled_at is not None
        cancelled.assert_called_once_with('stripe', 'old')
        assert refunds_told(env) == []
        old.ends_at = utcnow() - timedelta(minutes=1)
        db.session.commit()
        end_expired_prepaid()
        assert old.status == 'ended' and new.status == 'active'

    def test_an_earlier_cancellation_keeps_its_time_and_its_end(self, env):
        when, ends = utcnow() - timedelta(days=3), utcnow() + timedelta(days=9)
        old = holds(env, env.three_year, 335, ends_at=ends, cancelled_at=when)
        assert not move_to(env.member, env.two_month, 1500).waits_paid_yearly   # its refund is told already
        buys(env, env.two_month, renews_at=ends)
        assert (old.status, old.ends_at, old.cancelled_at) == ('active', ends, when)

    def test_a_bitcoin_period_starts_when_the_card_plan_runs_out(self, env):
        old = holds(env, env.three_month, 12)
        assert buys(env, env.two_month_btc, 1500).current_period_end == old.ends_at + timedelta(days=30)

    def test_free_time_on_a_higher_tier_runs_on(self, env):
        gift = holds(env, env.three_month, 25, reference='gift:1', paid=False, provider_kind='gift')
        move = move_to(env.member, env.one_month, 200)
        assert move.waits_for == env.three_month.title and not move.waits_paid_yearly
        buys(env, env.one_month, renews_at=gift.current_period_end)
        assert gift.status == 'active'

    def test_nobody_is_reminded_to_renew_what_they_moved_from(self, env):
        holds(env, env.three_month_btc, 5)
        buys(env, env.one_month, renews_at=utcnow() + timedelta(days=5))
        with patch('app.payments.core.send_prepaid_reminder') as mail:
            assert remind_expiring_prepaid() == 0
        assert not mail.called

    def test_one_with_nothing_paid_for_ends_at_once(self, env):
        old = holds(env, env.three_month, 20, paid=False)
        assert move_to(env.member, env.one_month, 200) == TierMove()
        buys(env, env.one_month, 200)
        assert old.status == 'ended'

    def test_back_up_before_it_ends_replaces_only_the_lower_one(self, env):
        old = holds(env, env.three_year, 335)
        waiting = buys(env, env.two_year, renews_at=old.renews_at)
        assert move_to(env.member, env.three_year, 90000) == TierMove()
        assert starts_after(env.member, env.three_year) == old.ends_at
        buys(env, env.three_year, reference='again', renews_at=old.ends_at)
        assert waiting.status == 'ended' and refunds_told(env) == []


class TestWhatARefundTakesWithIt:
    """Time refunded can't pay for anything else: not through a page opened before, nor a plan waiting for it, nor a
    credit already given."""

    def refund(self, env, how, row):
        if how == 'reported':
            apply_event(row.provider_kind, 'evt_refund', [Refunded(row.provider_reference)])
        else:
            end_refunded(row)

    @pytest.mark.parametrize('offer', ['two_year', 'three_month'], ids=['lower', 'same'])
    def test_a_page_opened_before_cancelling_gives_nothing_free(self, env, cancelled, offer):
        old = holds(env, env.three_year, 335, created_at=utcnow() - timedelta(days=30))
        first_charge = first_charge_after(env.member, getattr(env, offer))
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel'):
            assert cancel_subscription(old)[0].amount_minor > 70000
        new = buys(env, getattr(env, offer), renews_at=first_charge)
        assert new.status == 'mismatch' and old.status == 'active'
        cancelled.assert_called_once_with('stripe', 'new')

    def test_one_that_waits_only_for_what_is_still_held_starts(self, env):
        old = holds(env, env.three_month, 1)
        assert buys(env, env.two_month, renews_at=utcnow() + timedelta(hours=47)).status == 'active'
        assert old.status == 'active'

    @pytest.mark.parametrize('how', ['reported', 'by_an_admin'])
    def test_a_plan_waiting_for_it_ends_too(self, env, cancelled, how):
        old = holds(env, env.three_year, 335)
        waiting = buys(env, env.two_year, renews_at=old.renews_at)
        cancelled.reset_mock()
        self.refund(env, how, old)
        assert old.status == waiting.status == 'ended'
        assert {call.args for call in cancelled.call_args_list} == {('stripe', 'old'), ('stripe', 'new')}

    def test_so_does_one_that_had_replaced_it(self, env):
        old = holds(env, env.three_year, 335)
        waiting = buys(env, env.three_month, renews_at=old.renews_at)
        assert old.status == 'ended'
        self.refund(env, 'reported', old)
        assert waiting.status == 'ended'

    @pytest.mark.parametrize('how', ['reported', 'by_an_admin'])
    def test_a_credit_held_for_an_open_page_is_forgotten(self, env, how):
        old = holds(env, env.one_year, 335)
        move = reserve_credit(env.member, env.three_month, 10000)
        self.refund(env, how, old)
        assert buys(env, env.three_month, 10000 - move.credit_minor).status == 'mismatch'

    def test_a_credit_already_given_is_worth_that_much_less(self, env):
        """Else the time would be paid back twice: with its own payment, and in the higher tier's refund."""
        first = holds(env, env.one_month_btc, 15, reference='first', status='ended')
        holds(env, env.one_month_btc, 45, reference='second')
        move = reserve_credit(env.member, env.three_month_btc, 10000)
        buys(env, env.three_month_btc, 10000 - move.credit_minor)
        credit = TierCredit.query.one()
        before, taken = credit.amount_minor, credit.sources[str(Payment.query.filter_by(provider_reference='first').one().id)]
        self.refund(env, 'reported', first)
        assert 95 <= taken <= 100 and credit.amount_minor == before - taken == sum(credit.sources.values())

    def test_free_time_funds_no_credit_and_another_refund_leaves_it_alone(self, env):
        holds(env, env.one_month, 45, reference='gift:1', paid=False, provider_kind='gift')
        paid = holds(env, env.one_month_btc, 15, reference='first')
        new = buys(env, env.three_month_btc, 10000 - reserve_credit(env.member, env.three_month_btc, 10000).credit_minor)
        credit = TierCredit.query.one()
        source = Payment.query.filter_by(provider_reference=paid.provider_reference).one()
        assert credit.sources == {str(source.id): credit.amount_minor}
        self.refund(env, 'reported', new)
        assert credit.amount_minor == sum(credit.sources.values()) > 0

    def test_a_credit_made_of_that_one_shrinks_in_step(self, env):
        """One to Two to Three, all paid in full; then One's payment is refunded. What it put into Two had all gone on
        into Three, as Two was not yet used."""
        first = holds(env, env.one_month_btc, 29, reference='first')
        buys(env, env.two_month_btc, 1500 - reserve_credit(env.member, env.two_month_btc, 1500).credit_minor, 'two')
        buys(env, env.three_month_btc, 10000 - reserve_credit(env.member, env.three_month_btc, 10000).credit_minor, 'three')
        into_two, into_three = TierCredit.query.order_by(TierCredit.id)
        put_in, before = into_two.amount_minor, into_three.amount_minor
        self.refund(env, 'reported', first)
        assert into_two.amount_minor == 0
        assert put_in - 3 <= before - into_three.amount_minor <= put_in + 3

    @pytest.mark.parametrize('how', ['reported', 'by_an_admin'])
    def test_a_bitcoin_period_queued_behind_it_starts_now(self, env, how):
        old = holds(env, env.three_year, 335)
        queued = buys(env, env.two_month_btc, 1500)
        assert queued.current_period_end > utcnow() + timedelta(days=360)
        self.refund(env, how, old)
        left = queued.current_period_end - utcnow()
        assert queued.status == 'active' and timedelta(days=29, hours=23) < left <= timedelta(days=30)

    def test_free_time_queued_behind_it_does_too_and_keeps_its_length(self, env):
        old = holds(env, env.three_month, 20)
        end = old.renews_at + timedelta(days=60)
        gift = holds(env, env.three_month, 80, reference='gift:1', paid=False, provider_kind='gift',
                     current_period_end=end, ends_at=end)
        self.refund(env, 'reported', old)
        assert timedelta(days=59, hours=23) < gift.current_period_end - utcnow() <= timedelta(days=60)
        assert abs(gift.ends_at - gift.current_period_end) < timedelta(minutes=1)

    def test_the_first_of_two_bitcoin_periods_leaves_the_second(self, env):
        first = buys(env, env.two_month_btc, 1500, 'first')
        second = buys(env, env.two_month_btc, 1500, 'second')
        self.refund(env, 'reported', first)
        assert second.status == 'active'
        assert timedelta(days=29, hours=23) < second.current_period_end - utcnow() <= timedelta(days=30)

    def test_a_migrated_plan_with_no_offer_just_ends(self, env):
        old = holds(env, env.one_month, 20, paid=False, offer_id=None)
        self.refund(env, 'by_an_admin', old)
        assert old.status == 'ended'

    @pytest.mark.parametrize('values', [{'renews_at': None}, {'ends_at': utcnow() - timedelta(hours=1)}],
                             ids=['no_dates', 'spent'])
    def test_one_with_no_time_left_moves_nothing(self, env, values):
        old = holds(env, env.three_month, 20, **values)
        gift = holds(env, env.three_month, 80, reference='gift:1', paid=False, provider_kind='gift')
        end = gift.current_period_end
        self.refund(env, 'reported', old)
        assert gift.current_period_end == end

    def test_a_credit_over_the_price_names_only_what_it_took(self, env):
        holds(env, env.two_year_btc, 100, reference='first', status='ended')
        holds(env, env.two_year_btc, 465, reference='second')
        buys(env, env.three_month_btc, 10000 - reserve_credit(env.member, env.three_month_btc, 10000).credit_minor)
        assert sum(TierCredit.query.one().sources.values()) == 9950

    def test_a_code_spent_on_another_page_is_not_used_again(self, env):
        holds(env, env.one_year, 335)
        code = PromoCode(code='spring', kind='percent', percent=20)
        db.session.add(code)
        db.session.commit()
        use = reserve(env.member, code, env.three_month)
        move = reserve_credit(env.member, env.three_month, use.expected_minor, use)
        reserve(env.member, code, env.two_month)
        assert buys(env, env.three_month, 8000 - move.credit_minor).status == 'mismatch'
        assert PromoCodeUse.query.one().payment_id is None


class TestWhatARefundGivesBack:
    """A period bought while time is held takes over what it follows. Refunded, it gives that back: the time was paid for
    or given on its own."""

    def refund(self, env, how, row):
        if how == 'reported':
            apply_event(row.provider_kind, f'evt_refund_{row.provider_reference}', [Refunded(row.provider_reference),
                                                                                   SubscriptionEnded(row.provider_reference)])
        else:
            end_refunded(row)

    def later(self, days):
        """Let `days` pass, by moving every date a plan has that much back."""
        for row in MemberSubscription.query:
            for name in ('created_at', 'current_period_end', 'renews_at', 'ends_at', 'ended_at', 'cancelled_at'):
                if getattr(row, name) is not None:
                    setattr(row, name, getattr(row, name) - timedelta(days=days))
        db.session.commit()

    def days_left(self, env):
        return (held_until(env.member, 'tiers') - utcnow()) / timedelta(days=1)

    @pytest.mark.parametrize('how', ['reported', 'by_an_admin'])
    def test_the_second_of_two_bitcoin_periods_leaves_the_first(self, env, how):
        first = buys(env, env.two_month_btc, 1500, 'first')
        second = buys(env, env.two_month_btc, 1500, 'second')
        assert first.status == 'ended'
        self.refund(env, how, second)
        assert first.status == 'active' and second.status == 'ended'
        assert first.ended_at is None and first.cancelled_at is None and first.ends_at is None
        assert 29.9 < self.days_left(env) <= 30
        assert [row.status for row in Payment.query.order_by(Payment.id)] == ['paid', 'refunded']
        self.refund(env, how, first)
        assert first.status == 'ended' and self.days_left(env) <= 0

    @pytest.mark.parametrize('order, left', [(('second', 'third'), 30), (('third', 'second'), 30), (('first', 'third'), 30),
                                             (('third', 'first'), 30), (('third',), 60), (('second', 'third', 'first'), 0)],
                             ids=lambda value: '-'.join(value) if isinstance(value, tuple) else 'leaves')
    def test_of_three_each_refund_takes_only_its_own(self, env, order, left):
        rows = {name: buys(env, env.two_month_btc, 1500, name) for name in ('first', 'second', 'third')}
        for name in order:
            self.refund(env, 'reported', rows[name])
        assert left - 0.1 < max(self.days_left(env), 0) <= left
        held = [name for name, row in rows.items() if row.status == 'active']
        assert len(held) == (1 if left else 0) and not set(held) & set(order)

    def test_a_card_plan_it_replaced_runs_to_the_end_of_what_was_paid(self, env):
        """The provider stopped charging it when it was replaced, so it does not renew."""
        card = holds(env, env.two_month, 20)
        bitcoin = buys(env, env.two_month_btc, 1500)
        apply_event('stripe', 'evt_deleted', [SubscriptionEnded('old')])
        self.refund(env, 'reported', bitcoin)
        assert card.status == 'active' and card.ends_at == card.renews_at and card.cancelled_at is not None
        assert 19.9 < self.days_left(env) <= 20

    def test_one_already_cancelled_keeps_its_end(self, env):
        card = holds(env, env.two_year, 300, ends_at=utcnow() + timedelta(days=12))
        bitcoin = buys(env, env.two_month_btc, 1500)
        self.later(5)
        self.refund(env, 'reported', bitcoin)
        assert card.status == 'active' and 6.9 < self.days_left(env) <= 7

    def test_so_does_a_cancelled_bitcoin_period(self, env):
        first = holds(env, env.two_year_btc, 300, ends_at=utcnow() + timedelta(days=12), cancelled_at=utcnow())
        self.refund(env, 'reported', buys(env, env.two_month_btc, 1500))
        assert first.status == 'active' and first.ends_at is not None and first.cancelled_at is not None
        assert 11.9 < self.days_left(env) <= 12

    def test_the_providers_late_word_on_a_replaced_plan_does_not_undo_its_cancelled_end(self, env):
        """Its end has passed by then, and the rest of its year was refunded."""
        card = holds(env, env.two_year, 300, ends_at=utcnow() + timedelta(days=12))
        bitcoin = buys(env, env.two_month_btc, 1500)
        self.later(13)
        apply_event('stripe', 'evt_deleted', [SubscriptionEnded('old')])
        self.refund(env, 'reported', bitcoin)
        assert card.status == 'ended' and self.days_left(env) <= 0

    def test_a_gift_it_replaced_comes_back(self, env):
        gift = holds(env, env.two_month, 20, reference='gift:1', paid=False, provider_kind='gift')
        bitcoin = buys(env, env.two_month_btc, 1500)
        self.refund(env, 'reported', bitcoin)
        assert gift.status == 'active' and 19.9 < self.days_left(env) <= 20

    def test_time_that_ran_out_meanwhile_does_not(self, env):
        first = buys(env, env.two_month_btc, 1500, 'first')
        second = buys(env, env.two_month_btc, 1500, 'second')
        self.later(31)
        self.refund(env, 'reported', second)
        assert first.status == second.status == 'ended'

    def test_nor_does_time_taken_off_a_higher_tier(self, env):
        first = buys(env, env.one_month_btc, 200, 'first')
        up = buys(env, env.three_month_btc, 10000 - reserve_credit(env.member, env.three_month_btc, 10000).credit_minor, 'up')
        self.refund(env, 'reported', up)
        assert first.status == up.status == 'ended'

    def test_a_plan_waiting_for_the_refunded_time_gives_back_what_it_replaced(self, env, cancelled):
        """Two bitcoin periods, then a card plan first charged after both. With the second refunded the card plan would be
        free for a month, so it ends; the first period is still paid for."""
        first = buys(env, env.two_month_btc, 1500, 'first')
        second = buys(env, env.two_month_btc, 1500, 'second')
        card = buys(env, env.two_month, reference='card', renews_at=second.current_period_end)
        cancelled.reset_mock()
        self.refund(env, 'reported', second)
        assert card.status == second.status == 'ended' and first.status == 'active'
        assert 29.9 < self.days_left(env) <= 30
        cancelled.assert_called_once_with('stripe', 'card')

    def test_one_waiting_for_time_still_paid_for_is_left_alone(self, env):
        """An old period's refund takes nothing from what the card plan waits for."""
        old = buys(env, env.two_month_btc, 1500, 'old')
        self.later(31)
        first = buys(env, env.two_month_btc, 1500, 'first')
        card = buys(env, env.two_month, reference='card', renews_at=first.current_period_end)
        self.refund(env, 'reported', old)
        assert card.status == 'active' and first.status == 'ended' and first.replaced_by_id == card.id

    def test_a_reward_does_not_outlive_the_refunded_period_it_followed(self, env):
        """The reward and the period it followed are both replaced; then that period is refunded, and the later one."""
        first = buys(env, env.two_month_btc, 1500, 'first')
        reward = holds(env, env.two_month_btc, 60, reference='reward:1', paid=False, provider_kind='reward',
                       current_period_end=first.current_period_end + timedelta(days=30))
        second = buys(env, env.two_month_btc, 1500, 'second')
        assert 89.9 < self.days_left(env) <= 90 and reward.replaced_by_id == second.id
        with patch('app.payments.core.tell') as told:
            self.refund(env, 'reported', first)
        told.assert_called_once_with('withdrawn', env.member.id, reward.id)
        assert 29.9 < self.days_left(env) <= 30
        self.refund(env, 'reported', second)
        assert reward.status == first.status == second.status == 'ended' and self.days_left(env) <= 0

    def test_a_reward_replaced_with_a_period_still_paid_for_comes_back(self, env):
        first = buys(env, env.two_month_btc, 1500, 'first')
        reward = holds(env, env.two_month_btc, 60, reference='reward:1', paid=False, provider_kind='reward')
        self.refund(env, 'reported', buys(env, env.two_month_btc, 1500, 'second'))
        assert reward.status == first.status == 'active' and 59.9 < self.days_left(env) <= 60

    def test_the_donor_mark_follows(self, env):
        env.two_month_btc.grants_donor = True
        db.session.commit()
        buys(env, env.two_month_btc, 1500, 'first')
        self.refund(env, 'reported', buys(env, env.two_month_btc, 1500, 'second'))
        assert env.member.donor_until is not None


class TestCancellingWithYearsStacked:
    """A bitcoin year bought while another runs follows it. Cancelled, the membership ends with its month, and what is
    left of every year paid for is refunded, each by its own payment."""

    def two_years(self, env, used=100, paid=(13500, 13500)):
        """Two bitcoin years, the first with `used` days gone; the second has just been bought."""
        first = holds(env, env.two_year_btc, 365 - used, reference='first')
        Payment.query.filter_by(provider_reference='first').one().amount_minor = paid[0]
        db.session.commit()
        env.two_year_btc.amount_minor = paid[1]
        return first, buys(env, env.two_year_btc, paid[1], 'second')

    def worth(self, amount, first, until):
        """What is left of the first year after `until`, by its share of the year."""
        return amount * ((first.current_period_end - until) / timedelta(days=365))

    def test_the_rest_of_the_first_and_all_of_the_second_are_refunded(self, env):
        first, second = self.two_years(env)
        cancel_subscription(second)
        assert 27 < (held_until(env.member, 'tiers') - utcnow()) / timedelta(days=1) <= 31
        [told] = refunds_told(env)
        assert abs(told - (self.worth(13500, first, second.ends_at) + 13500)) <= 2

    def test_each_year_by_what_was_paid_for_it(self, env):
        first, second = self.two_years(env, paid=(9000, 12000))
        cancel_subscription(second)
        [told] = refunds_told(env)
        assert abs(told - (self.worth(9000, first, second.ends_at) + 12000)) <= 2

    def test_three_years_too(self, env):
        first, second = self.two_years(env)
        cancel_subscription(buys(env, env.two_year_btc, 13500, 'third'))
        third = MemberSubscription.query.filter_by(provider_reference='third').one()
        [told] = refunds_told(env)
        assert abs(told - (self.worth(13500, first, third.ends_at) + 27000)) <= 2

    def test_a_card_year_it_took_over_is_refunded_too(self, env):
        card = holds(env, env.two_year, 265, created_at=utcnow() - timedelta(days=100))
        bitcoin = buys(env, env.two_year_btc, 13500)
        cancel_subscription(bitcoin)
        year = card.renews_at - months_after(card.renews_at, -12)
        [told] = refunds_told(env)
        assert abs(told - (13500 * ((card.renews_at - bitcoin.ends_at) / year) + 13500)) <= 2

    def test_years_in_two_currencies_are_refunded_each_in_its_own(self, env):
        first, second = self.two_years(env)
        Payment.query.filter_by(provider_reference='first').one().currency = 'eur'
        db.session.commit()
        cancel_subscription(second)
        notes = Notification.query.filter_by(subtype=SUBTYPE, user_id=env.admin.id)
        told = {note.targets['currency']: note.targets['amount_minor'] for note in notes}
        assert told['usd'] == 13500 and abs(told['eur'] - self.worth(13500, first, second.ends_at)) <= 2

    def test_a_free_year_it_followed_is_worth_nothing(self, env):
        holds(env, env.two_year_btc, 265, reference='gift:1', paid=False, provider_kind='gift')
        cancel_subscription(buys(env, env.two_year_btc, 13500))
        assert refunds_told(env) == [13500]

    def test_a_year_cancelled_before_the_second_was_bought_is_not_refunded_again(self, env):
        first = holds(env, env.two_year_btc, 265, reference='first', created_at=utcnow() - timedelta(days=100))
        cancel_subscription(first)
        [before] = refunds_told(env)
        second = buys(env, env.two_year_btc, 13500, 'second')
        cancel_subscription(second)
        used = 13500 * ((second.ends_at - first.ends_at) / timedelta(days=365))
        told = refunds_told(env)
        assert told[0] == before and len(told) == 2 and abs(told[1] - (13500 - used)) <= 2

    def test_a_year_followed_by_a_month_is_refunded_too(self, env):
        first = holds(env, env.two_year_btc, 265, reference='first')
        month = buys(env, env.two_month_btc, 1500, 'month')
        cancel_subscription(month)
        [told] = refunds_told(env)
        assert abs(told - (self.worth(13500, first, month.ends_at) + 1500)) <= 2

    def test_bitcoin_months_bought_ahead_are_refunded_too(self, env):
        """Ten days left, then two months more: the membership ends a month from the last purchase."""
        first = holds(env, env.two_month_btc, 10, reference='first')
        second, third = (buys(env, env.two_month_btc, 1500, name) for name in ('second', 'third'))
        cancel_subscription(third)
        unused = (third.current_period_end - third.ends_at) / timedelta(days=30)
        [told] = refunds_told(env)
        assert 1.2 < unused < 1.5 and abs(told - 1500 * unused) <= 2
        assert first.ends_at is None and second.ends_at == third.ends_at

    def test_a_month_bought_on_its_own_is_not(self, env):
        """Thirty days can outlast a calendar month by a day or two; that is no month bought ahead."""
        only = buys(env, env.two_month_btc, 1500)
        only.created_at = only.created_at.replace(month=2, day=1)
        only.current_period_end = only.created_at + timedelta(days=30)
        only.ends_at = months_after(only.created_at, 1)
        assert only.ends_at < only.current_period_end and refund_due(only, env.two_month_btc) is None

    def test_nor_is_a_free_month(self, env):
        holds(env, env.two_month_btc, 20, reference='gift:1', paid=False, provider_kind='gift')
        gift = holds(env, env.two_month_btc, 50, reference='gift:2', paid=False, provider_kind='gift')
        gift.ends_at = utcnow() + timedelta(days=30)
        assert refund_due(gift, env.two_month_btc) is None

    def twice_within_the_hour(self, env):
        """The same card year bought twice, minutes apart: the second waits for the first, and was never charged."""
        first = buys(env, env.two_year, 13500, 'first', renews_at=months_after(utcnow(), 12))
        return first, buys(env, env.two_year, reference='second', renews_at=first.renews_at)

    def test_one_payment_is_refunded_once(self, env):
        first, second = self.twice_within_the_hour(env)
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel'):
            cancel_subscription(second)
        [told] = refunds_told(env)
        assert 12000 < told < 13500 and Payment.query.count() == 1
        assert first.ends_at == second.ends_at

    def test_and_credited_once(self, env):
        self.twice_within_the_hour(env)
        assert 13000 < move_to(env.member, env.three_year, 90000).credit_minor <= 13500
        move = reserve_credit(env.member, env.three_year, 90000)
        up = buys(env, env.three_year, 90000 - move.credit_minor, 'up')
        assert sum(TierCredit.query.filter_by(subscription_id=up.id).one().sources.values()) == move.credit_minor
        assert refunds_told(env) == []

    def test_what_was_refunded_is_not_given_back_as_well(self, env):
        """The admin refunds the second in full and ends it: the first runs to the cancelled end, not to its own."""
        first, second = self.two_years(env)
        cancel_subscription(second)
        until = second.ends_at
        end_refunded(second)
        assert first.status == 'active' and held_until(env.member, 'tiers') == until

    def test_nor_credited_to_a_higher_tier(self, env):
        _first, second = self.two_years(env)
        cancel_subscription(second)
        move = move_to(env.member, env.three_year, 90000)
        assert 0 < move.credit_minor < 13500 * 32 // 365 and not move.refunds


class TestAGiftOfAHigherTier:
    """A gift code for a higher tier than the one held gives it from now, for as long as the gift is, and the lower tier
    runs on beside it."""

    def gift(self, env, offer, periods=1, code='gift-up'):
        row = PromoCode(code=code, kind='gift', offer_id=offer.id, periods=periods)
        db.session.add(row)
        db.session.commit()
        return start_gift(env.member, row)

    def days(self, moment):
        return (moment - utcnow()) / timedelta(days=1)

    @pytest.mark.parametrize('held', ['two_year_btc', 'two_year'], ids=['bitcoin', 'card'])
    def test_it_ends_when_the_gift_does_and_the_lower_tier_is_still_held(self, env, held, cancelled):
        lower_plan = holds(env, getattr(env, held), 200)
        gift = self.gift(env, env.three_month)
        assert 29.9 < self.days(gift.current_period_end) <= 30
        gift.current_period_end = utcnow() - timedelta(minutes=1)
        db.session.commit()
        end_expired_prepaid()
        assert (gift.status, lower_plan.status) == ('ended', 'active')
        assert 199.9 < self.days(held_until(env.member, 'tiers')) <= 200
        cancelled.assert_not_called()

    def redeem(self, env, offer):
        """The message a member sees on using a code for `offer`."""
        db.session.add(PromoCode(code='gift-up', kind='gift', offer_id=offer.id, periods=1))
        db.session.commit()
        with env.app.test_request_context():
            g.pop('csrf_token', None)
            token = generate_csrf()
            raw = flask_session['csrf_token']
        with env.client.session_transaction() as session:
            session['csrf_token'] = raw
            session['_user_id'], session['_fresh'] = str(env.member.id), True
        env.client.post('/donations/redeem', data={'csrf_token': token, 'code': 'GIFT-UP'})
        with env.client.session_transaction() as session:
            return session['_flashes'][-1][1]

    def test_the_member_is_told_what_follows(self, env):
        """The highest of the lower tiers still held then: a card plan renews, and a year outlasts the gift."""
        holds(env, env.two_month, 10, reference='card')
        holds(env, env.one_year_btc, 200, reference='year')
        said = self.redeem(env, env.three_month)
        until = (utcnow() + timedelta(days=30)).strftime('%Y-%m-%d')
        assert said == f'Thank you. You have {env.three_month.title} until {until}. After that you go back to ' \
                       f'{env.two_month.title}.'

    def test_a_lower_tier_over_by_then_is_not_named(self, env):
        holds(env, env.two_month_btc, 10)
        holds(env, env.one_month, 10, reference='waiting', paid=False, ends_at=utcnow() + timedelta(days=5))
        assert self.redeem(env, env.three_month).startswith('Thank you. Your subscription now runs until')

    def test_on_the_same_or_a_higher_tier_it_still_follows(self, env):
        holds(env, env.two_year_btc, 200)
        assert 229.9 < self.days(self.gift(env, env.two_month).current_period_end) <= 230
        assert 259.9 < self.days(self.gift(env, env.one_month, code='gift-down').current_period_end) <= 260

    def test_refunding_the_lower_tier_takes_nothing_from_it(self, env):
        holds(env, env.two_month_btc, 20)
        gift = self.gift(env, env.three_month)
        apply_event('btcpay', 'evt_refund', [Refunded('old')])
        assert 29.9 < self.days(gift.current_period_end) <= 30


class TestCancellingBeforeTheFirstCharge:
    """A card plan bought while time is held is first charged when that runs out. Cancelled before then, nothing of it
    was paid for, so what it had taken over runs on to its own end."""

    def waiting(self, env, **values):
        """A bitcoin year with 335 days left, and the card plan that waits for them."""
        old = holds(env, env.two_year_btc, 335, **values)
        return old, buys(env, env.two_year, renews_at=first_charge_after(env.member, env.two_year))

    def press_cancel(self, env, row):
        with env.app.test_request_context():
            g.pop('csrf_token', None)
            token = generate_csrf()
            raw = flask_session['csrf_token']
        with env.client.session_transaction() as session:
            session['csrf_token'] = raw
            session['_user_id'], session['_fresh'] = str(env.member.id), True
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel') as cancel:
            env.client.post(f'/donations/subscriptions/{row.id}/cancel', data={'csrf_token': token})
        cancel.assert_called_once_with(row.provider_reference)
        with env.client.session_transaction() as session:
            return [message for _, message in session.get('_flashes', [])]

    def test_the_member_keeps_what_they_paid_for_and_is_told(self, env):
        old, card = self.waiting(env)
        said = self.press_cancel(env, card)
        assert card.status == 'ended' and card.cancelled_at is not None and card.ends_at is None
        assert old.status == 'active' and old.ends_at is None and old.cancelled_at is None
        assert said == [f'Your subscription was cancelled before its first payment. What you already had runs until '
                        f'{old.current_period_end:%Y-%m-%d}.']
        assert refunds_told(env) == []

    def test_a_year_given_back_can_then_be_cancelled_for_its_refund(self, env):
        old, card = self.waiting(env, created_at=utcnow() - timedelta(days=30))
        payment = Payment.query.one()
        payment.created_at = old.created_at
        db.session.commit()
        self.press_cancel(env, card)
        assert old.status == 'active' and old.replaced_by_id is None
        with patch('app.payments.adapters.btcpay_adapter.BtcpayAdapter.cancel'):
            [due] = cancel_subscription(old)
        assert due is not None and refunds_told(env) == [due.amount_minor]

    @pytest.mark.parametrize('by_member', [True, False])
    def test_so_does_one_ended_at_the_provider(self, env, by_member):
        old, card = self.waiting(env)
        apply_event('stripe', 'evt_deleted', [SubscriptionEnded('new', by_member=by_member)])
        assert card.status == 'ended' and old.status == 'active' and old.replaced_by_id is None
        assert timedelta(days=334, hours=23) < held_until(env.member, 'tiers') - utcnow() <= timedelta(days=335)

    def test_the_providers_word_after_cancelling_here_changes_nothing(self, env):
        old, card = self.waiting(env)
        self.press_cancel(env, card)
        apply_event('stripe', 'evt_deleted', [SubscriptionEnded('new', by_member=True)])
        assert card.status == 'ended' and old.status == 'active'

    def test_one_charged_already_runs_to_its_months_end(self, env):
        """What it had taken over has run out by then."""
        card = holds(env, env.two_year, 300)
        said = self.press_cancel(env, card)
        assert card.status == 'active' and said[0] == f'Your subscription will run until {card.ends_at:%Y-%m-%d}.'

    def test_one_whose_time_is_over_ends_with_no_date_to_give(self, env):
        overdue = holds(env, env.two_month, -1, paid=False)
        assert self.press_cancel(env, overdue) == ['Your regular donation has been cancelled.']
        assert overdue.status == 'ended'

    def test_one_waiting_with_nothing_left_to_give_back_does_too(self, env):
        old, card = self.waiting(env)
        old.current_period_end = utcnow() - timedelta(minutes=1)
        db.session.commit()
        self.press_cancel(env, card)
        assert old.status == 'ended' and card.status == 'active' and card.ends_at is not None


@pytest.fixture
def stripe():
    with patch('app.payments.adapters.stripe_adapter.StripeAdapter.checkout', return_value='https://stripe.example/s') as made:
        yield made


def before_paying(env, offer, seen=None):
    """The page after choosing `offer`: (its table, its notices). The parsed page is added to `seen`."""
    with env.app.test_request_context():
        g.pop('csrf_token', None)
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with env.client.session_transaction() as session:
        session['csrf_token'], session['_user_id'], session['_fresh'] = raw, str(env.member.id), True
    answer = env.client.post(f'/donations/checkout/{offer.id}', data={'csrf_token': token})
    page = BeautifulSoup(answer.get_data(as_text=True), 'html.parser')
    if seen is not None:
        seen.append(page)
    return {row.th.get_text(strip=True): row.td.get_text(' ', strip=True) for row in page.select('main table tr')}, \
        ' '.join(note.get_text(' ', strip=True) for note in page.select('main .alert-info, main .m-notice'))


class TestThePageBeforePaying:
    @pytest.fixture(autouse=True, params=['classic', 'modern'])
    def ui(self, request, env):
        """Both sets of templates say the same."""
        configure(modern_ui_available=True, default_ui=request.param)
        return request.param

    def test_moving_up_shows_the_credit_and_what_is_left_to_refund(self, env, stripe):
        holds(env, env.two_year, 335)
        table, notes = before_paying(env, env.three_month)
        assert table['Unused time on your plan'] == '−$99.50, first payment only' and table['Total'] == '$0.50'
        assert 'We will refund $24' in notes
        assert stripe.call_args.kwargs['credit_minor'] == 9950

    def test_free_time_given_up_is_said(self, env, stripe):
        holds(env, env.one_month, 25, reference='gift:1', paid=False, provider_kind='gift')
        table, notes = before_paying(env, env.three_month)
        assert 'Your free time on One, month (stripe) ends when you pay' in notes
        assert table['Total'] == '$100.00' and 'Unused time on your plan' not in table

    def test_moving_down_says_until_when_and_how_to_be_refunded_instead(self, env, stripe):
        old = holds(env, env.three_year, 335)
        table, notes = before_paying(env, env.two_month)
        assert f'You keep Three, year (stripe) until {old.renews_at:%Y-%m-%d}' in notes
        assert 'rest of your year refunded instead' in notes and f'{old.renews_at:%Y-%m-%d}' in table['Covers']

    def test_each_ui_answers_with_its_own_page(self, env, stripe, ui):
        holds(env, env.one_month, 25, reference='gift:1', paid=False, provider_kind='gift')
        before_paying(env, env.three_month, seen := [])
        assert (seen[0].select_one('main .m-notice, .m-page .m-notice') is not None) == (ui == 'modern')

    def test_a_month_has_no_such_refund(self, env, stripe):
        holds(env, env.three_month, 12)
        assert 'refunded instead' not in before_paying(env, env.two_month)[1]


def test_a_bitcoin_invoice_asks_the_reduced_price_and_says_why(env):
    holds(env, env.one_month_btc, 15)
    with respx.mock() as router:
        route = router.post(INVOICES).mock(return_value=httpx.Response(200, json={'id': 'inv1'}))
        table, _notes = before_paying(env, env.three_month_btc)
    off = TierCredit.query.one().amount_minor
    assert table['Unused time on your plan'] == f'−${off / 100:.2f}' and table['Total'] == f'${100 - off / 100:.2f}'
    described = json.loads(route.calls[0].request.content)['metadata']['itemDesc']
    assert f'$100.00 - unused time ${off / 100:.2f} = ${100 - off / 100:.2f}' in described
