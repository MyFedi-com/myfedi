"""When a subscription ends, for every provider. One its member cancels here ends with its current subscription month,
or when what was paid for runs out if that is sooner. A whole refund ends it at once. A cancelled yearly plan's unused
months are owed back pro rata.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import current_app, g, session as flask_session
from flask_wtf.csrf import generate_csrf
from sqlalchemy import event

from app import db
from app.models import Notification, Site, utcnow
from app.tables.payments import MemberSubscription, Offer, Payment
from app.payments.core import apply_event, cancel_subscription, end_expired_prepaid, remind_expiring_prepaid
from app.payments.ending import end_at_month_end, month_end, months_after, scheduled_end
from app.payments.events import Paid, Refunded, SubscriptionEnded, SubscriptionStarted
from app.payments.holding import first_charge_after, held_until, starts_after
from app.payments.offers import money
from app.payments.refunds import SUBTYPE, refund_due
from tests.factories import grant_permission, make_admin, make_user


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    """One offer of each sort (monthly, yearly, prepaid yearly and a one-off) and a member who holds none of them."""
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    monkeypatch.setitem(current_app.config, 'STRIPE_SECRET_KEY', 'sk_test')
    monthly = Offer(provider_kind='stripe', kind='subscription', title='Furcas', offer_group='tiers',
                    provider_price_id='price_m', amount_minor=666, currency='usd', interval='month', grants_donor=True)
    yearly = Offer(provider_kind='stripe', kind='subscription', title='Furcas, yearly', offer_group='tiers',
                   provider_price_id='price_y', amount_minor=7500, currency='usd', interval='year')
    prepaid = Offer(provider_kind='btcpay', kind='subscription', title='Furcas (bitcoin)', offer_group='tiers',
                    amount_minor=7500, currency='usd', interval='year')
    gift = Offer(provider_kind='stripe', kind='donation', title='Tip', offer_group='tips', provider_price_id='price_t',
                 amount_minor=500, currency='usd', grants_donor=True)
    db.session.add_all([monthly, yearly, prepaid, gift])
    member = make_user(api_baseline.instance_local, 'member', local=True)
    db.session.commit()
    return SimpleNamespace(app=app, client=app.test_client(), monthly=monthly, yearly=yearly, prepaid=prepaid, gift=gift,
                           member=member)


@pytest.fixture(autouse=True)
def told():
    """Stands in for the task that cancels at the provider."""
    with patch('app.payments.core.cancel_at_provider') as cancel:
        yield cancel


def held(env, offer, started_days_ago, reference='sub_1', **values):
    """Give the member an active subscription that began `started_days_ago`."""
    kind = offer.provider_kind
    row = MemberSubscription(user_id=env.member.id, offer_id=offer.id, provider_kind=kind, provider_reference=reference,
                             status='active', created_at=utcnow() - timedelta(days=started_days_ago), **values)
    db.session.add(row)
    db.session.commit()
    return row


def post(env, path):
    """POST as the member, with a valid CSRF token."""
    with env.app.test_request_context():
        g.pop('csrf_token', None)
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with env.client.session_transaction() as session:
        session['csrf_token'] = raw
        session['_user_id'], session['_fresh'] = str(env.member.id), True
    return env.client.post(path, data={'csrf_token': token})


class TestTheMonth:
    @pytest.mark.parametrize('start, moment, end', [
        (datetime(2026, 1, 17, 9), datetime(2026, 1, 20), datetime(2026, 2, 17, 9)),
        (datetime(2026, 1, 17, 9), datetime(2026, 5, 1), datetime(2026, 5, 17, 9)),
        (datetime(2026, 1, 17, 9), datetime(2026, 5, 17, 9), datetime(2026, 6, 17, 9)),   # a month's last instant has gone
        (datetime(2026, 1, 31), datetime(2026, 2, 10), datetime(2026, 2, 28)),           # the day clamped to February
        (datetime(2026, 1, 31), datetime(2026, 3, 1), datetime(2026, 3, 31)),            # and back to the 31st after
        (datetime(2027, 12, 20), datetime(2028, 1, 25), datetime(2028, 2, 20)),          # over a year's end
    ], ids=['first', 'fifth', 'on_the_boundary', 'clamped', 'unclamped', 'new_year'])
    def test_months_count_from_the_start(self, start, moment, end):
        assert month_end(start, moment) == end

    def test_paid_for_running_out_sooner_ends_it_then(self, env):
        row = held(env, env.prepaid, 2, reference='inv_1', current_period_end=utcnow() + timedelta(days=3))
        assert scheduled_end(row, utcnow()) == row.current_period_end

    def test_a_renewal_date_sooner_ends_it_then(self, env):
        row = held(env, env.monthly, 2, renews_at=utcnow() + timedelta(days=5))
        assert scheduled_end(row, utcnow()) == row.renews_at

    def test_otherwise_the_month_does(self, env):
        row = held(env, env.yearly, 100, renews_at=utcnow() + timedelta(days=265))
        now = utcnow()
        assert scheduled_end(row, now) == month_end(row.created_at, now) < row.renews_at


class TestCancelling:
    def test_a_yearly_plan_ends_at_the_months_end_and_stops_being_charged_now(self, env):
        row = held(env, env.yearly, 100, renews_at=utcnow() + timedelta(days=265))
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel') as cancel:
            cancel_subscription(row)
        cancel.assert_called_once_with('sub_1')
        assert row.status == 'active' and row.ends_at == month_end(row.created_at, row.ends_at - timedelta(days=1))
        assert utcnow() < row.ends_at < row.renews_at

    def test_a_regular_donation_also_runs_to_the_months_end(self, env):
        row = held(env, env.monthly, 3)
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel'):
            cancel_subscription(row)
        assert row.status == 'active' and row.ends_at is not None

    def test_the_providers_ending_event_waits_for_it(self, env):
        row = held(env, env.monthly, 3)
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel'):
            cancel_subscription(row)
        apply_event('stripe', 'evt_deleted', [SubscriptionEnded(reference='sub_1')])
        assert row.status == 'active'

    def test_the_daily_sweep_ends_it_after(self, env):
        row = held(env, env.monthly, 40, ends_at=utcnow() - timedelta(minutes=1))
        end_expired_prepaid()
        assert row.status == 'ended'

    def test_a_prepaid_year_can_be_cancelled_and_ends_at_the_months_end(self, env):
        row = held(env, env.prepaid, 100, reference='inv_1', current_period_end=utcnow() + timedelta(days=265))
        answer = post(env, f'/donations/subscriptions/{row.id}/cancel')
        assert answer.status_code == 302
        assert row.status == 'active' and utcnow() < row.ends_at < row.current_period_end

    def test_a_cancelled_period_is_shown_as_such_and_not_offered_again(self, env):
        row = held(env, env.prepaid, 100, reference='inv_1', current_period_end=utcnow() + timedelta(days=265),
                   ends_at=utcnow() + timedelta(days=10))
        with env.client.session_transaction() as session:
            session['_user_id'], session['_fresh'] = str(env.member.id), True
        body = env.client.get('/donations').get_data(as_text=True)
        assert row.ends_at.strftime('%Y-%m-%d') in body and f'/donations/subscriptions/{row.id}/cancel' not in body

    def test_a_cancelled_period_is_not_reminded_to_pay_again(self, env):
        held(env, env.prepaid, 360, reference='inv_1', current_period_end=utcnow() + timedelta(days=5),
             ends_at=utcnow() + timedelta(days=5))
        with patch('app.payments.core.send_prepaid_reminder') as mail:
            assert remind_expiring_prepaid() == 0
        mail.assert_not_called()

    def test_cancelling_twice_changes_nothing(self, env):
        ends = utcnow() + timedelta(days=10)
        row = held(env, env.prepaid, 100, reference='inv_1', current_period_end=utcnow() + timedelta(days=265), ends_at=ends)
        assert post(env, f'/donations/subscriptions/{row.id}/cancel').status_code == 404
        assert row.ends_at == ends

    def test_a_gift_is_not_cancelled_by_its_member(self, env):
        row = held(env, env.prepaid, 1, reference='gift:1', current_period_end=utcnow() + timedelta(days=29))
        row.provider_kind = 'gift'
        db.session.commit()
        assert post(env, f'/donations/subscriptions/{row.id}/cancel').status_code == 404


class TestEndingAtTheMonthsEnd:
    def test_one_already_ending_that_soon_keeps_its_end(self, env):
        ends = utcnow() + timedelta(days=2)
        row = held(env, env.yearly, 100, renews_at=utcnow() + timedelta(days=265), ends_at=ends)
        assert end_at_month_end(row) is False and row.ends_at == ends

    def test_one_whose_paid_time_is_over_ends_now(self, env):
        row = held(env, env.prepaid, 400, reference='inv_1', current_period_end=utcnow() - timedelta(minutes=5))
        assert end_at_month_end(row) is True
        assert row.status == 'ended' and row.ends_at is None and row.ended_at is not None


class TestRefunds:
    def paid(self, env, offer, reference, kind='stripe'):
        apply_event(kind, f'evt_{reference}', [Paid(reference=reference, amount_minor=offer.amount_minor, currency='usd',
                                                     user_id=env.member.id, offer_id=offer.id)])

    def test_a_refunded_subscription_payment_ends_it_now(self, env, told):
        """A whole refund ends the plan at once, not at its month's end."""
        row = held(env, env.yearly, 100, renews_at=utcnow() + timedelta(days=265))
        self.paid(env, env.yearly, 'in_1')
        apply_event('stripe', 'evt_refund', [Refunded(reference='in_1')])
        assert Payment.query.filter_by(provider_reference='in_1').one().status == 'refunded'
        assert row.status == 'ended' and row.ends_at is None and row.ended_at is not None
        told.assert_called_once_with('stripe', 'sub_1')

    def test_a_refunded_monthly_renewal_gives_no_free_month(self, env, told):
        """Refunded just after renewing, the member does not keep the month that has just begun."""
        row = held(env, env.monthly, 31, renews_at=utcnow() + timedelta(days=30))
        self.paid(env, env.monthly, 'in_2')
        apply_event('stripe', 'evt_refund', [Refunded(reference='in_2')])
        assert row.status == 'ended'
        assert held_until(env.member, 'tiers') <= utcnow()

    def test_a_refunded_prepaid_period_ends_now(self, env, told):
        row = held(env, env.prepaid, 100, reference='inv_1', current_period_end=utcnow() + timedelta(days=265))
        self.paid(env, env.prepaid, 'inv_1', kind='btcpay')
        apply_event('btcpay', 'evt_invalid', [Refunded(reference='inv_1'), SubscriptionEnded(reference='inv_1')])
        assert row.status == 'ended' and row.ends_at is None

    def test_a_refunded_one_off_ends_no_subscription(self, env, told):
        row = held(env, env.monthly, 3)
        self.paid(env, env.gift, 'pi_1')
        apply_event('stripe', 'evt_refund', [Refunded(reference='pi_1')])
        assert row.ends_at is None and not told.called

    def test_one_whose_paid_time_is_already_over_ends_now(self, env, told):
        row = held(env, env.prepaid, 400, reference='inv_1', current_period_end=utcnow() - timedelta(minutes=5))
        self.paid(env, env.prepaid, 'inv_1', kind='btcpay')
        apply_event('btcpay', 'evt_invalid', [Refunded(reference='inv_1')])
        assert row.status == 'ended' and row.ends_at is None and row.ended_at is not None

    def test_one_already_set_to_end_ends_now_and_is_cancelled_at_the_provider(self, env, told):
        """Set to stop at a period end, the member could still turn it back on at the provider, so the provider is told
        to cancel it.
        """
        row = held(env, env.yearly, 100, renews_at=utcnow() + timedelta(days=265), ends_at=utcnow() + timedelta(days=2))
        self.paid(env, env.yearly, 'in_1')
        apply_event('stripe', 'evt_refund', [Refunded(reference='in_1')])
        assert row.status == 'ended' and row.ends_at is None
        told.assert_called_once_with('stripe', 'sub_1')


def settled(env, offer, reference, kind='stripe'):
    """Report the offer's payment by the member, as the provider's event would."""
    apply_event(kind, f'evt_{reference}', [Paid(reference=reference, amount_minor=offer.amount_minor, currency='usd',
                                                 user_id=env.member.id, offer_id=offer.id)])


class TestWhatARefundLeavesHeld:
    """A refunded or cancelled subscription holds time only until it ends, not until the end of the period it was paid
    for. A member who buys again is charged from then, and nothing more is given free.
    """

    def refunded_prepaid(self, env):
        row = held(env, env.prepaid, 100, reference='inv_1', current_period_end=utcnow() + timedelta(days=265))
        settled(env, env.prepaid, 'inv_1', kind='btcpay')
        apply_event('btcpay', 'evt_invalid', [Refunded(reference='inv_1')])
        assert row.status == 'ended'
        return row

    def test_a_refunded_prepaid_period_holds_nothing(self, env):
        self.refunded_prepaid(env)
        assert held_until(env.member, 'tiers') <= utcnow()
        assert first_charge_after(env.member, env.monthly) is None
        assert starts_after(env.member, env.prepaid) <= utcnow()

    def test_a_refunded_renewing_one_holds_nothing_paid_for(self, env):
        """With its payment refunded nothing of it stands paid for, so a new purchase is charged at once."""
        row = held(env, env.yearly, 100, renews_at=utcnow() + timedelta(days=265))
        settled(env, env.yearly, 'in_1')
        apply_event('stripe', 'evt_refund', [Refunded(reference='in_1')])
        assert row.status == 'ended'
        assert held_until(env.member, 'tiers') <= utcnow()
        assert first_charge_after(env.member, env.monthly) is None

    def test_a_cancelled_renewing_one_is_held_to_its_cancelled_end(self, env):
        """Cancelled, not refunded: paid for until its month's end, not until the renewal date it will not reach."""
        row = held(env, env.yearly, 100, renews_at=utcnow() + timedelta(days=265))
        settled(env, env.yearly, 'in_1')
        row.created_at = utcnow() - timedelta(minutes=5)   # so that its payment counts for it (SAME_CHECKOUT)
        db.session.commit()
        with patch('app.payments.core.adapter_for'):
            cancel_subscription(row)
        assert utcnow() < row.ends_at < row.renews_at
        assert held_until(env.member, 'tiers') == row.ends_at
        assert first_charge_after(env.member, env.monthly) == row.ends_at

    def test_a_paid_renewing_one_with_no_dates_holds_nothing_known(self, env):
        row = held(env, env.yearly, 0)
        settled(env, env.yearly, 'in_2')
        row.created_at = utcnow() - timedelta(minutes=5)
        db.session.commit()
        assert held_until(env.member, 'tiers') <= utcnow()

    def test_one_not_cancelled_is_held_as_before(self, env):
        prepaid = held(env, env.prepaid, 10, reference='inv_2', current_period_end=utcnow() + timedelta(days=200))
        assert held_until(env.member, 'tiers') == prepaid.current_period_end
        assert starts_after(env.member, env.prepaid) == prepaid.current_period_end


def payment(env, offer, amount_minor, reference, days_ago=100, kind=None, status='paid', currency='usd'):
    row = Payment(user_id=env.member.id, offer_id=offer.id, provider_kind=kind or offer.provider_kind,
                  provider_reference=reference, amount_minor=amount_minor, currency=currency, status=status,
                  created_at=utcnow() - timedelta(days=days_ago))
    db.session.add(row)
    db.session.commit()
    return row


def pro_rata(amount_minor, ends_at, paid_through):
    """What `refund_due` should give, worked out here from the calendar year that ends at `paid_through`."""
    tick = timedelta(microseconds=1)
    year = paid_through - months_after(paid_through, -12)
    return amount_minor * (min(paid_through - ends_at, year) // tick) // (year // tick)


@pytest.fixture
def admin(env, api_baseline):
    """A site admin, who is told of refunds to make."""
    user = make_admin(make_user(api_baseline.instance_local, 'treasurer', local=True))
    db.session.commit()
    g.admin_ids = [user.id]   # the request's admins, which env empties
    return user


def notices():
    return Notification.query.filter_by(subtype=SUBTYPE).all()


class TestAYearlyCancellationIsOwedTheRest:
    """A member who cancels a yearly plan keeps it to the end of the current subscription month, and the rest of the
    year is refunded pro rata. Refunds are made by hand, so whoever handles payments is told the amount, and so is the
    member.
    """

    def cancelled_yearly(self, env, paid=7500):
        row = held(env, env.yearly, 100, renews_at=utcnow() + timedelta(days=265))
        if paid is not None:
            payment(env, env.yearly, paid, 'in_1')
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel'):
            dues = cancel_subscription(row)
        return row, dues[0] if dues else None

    def test_the_admins_are_told_the_pro_rata_refund(self, env, admin):
        row, due = self.cancelled_yearly(env)
        assert due.amount_minor == pro_rata(7500, row.ends_at, row.renews_at) > 0
        assert (due.currency, due.unused_from, due.paid_through) == ('usd', row.ends_at, row.renews_at)
        [notice] = notices()
        assert notice.user_id == admin.id and notice.author_id == env.member.id
        assert notice.title == f'Yearly plan cancelled: refund {money(due.amount_minor, "usd")} to member'
        assert notice.url == '/admin/users?search=member'
        assert notice.targets['subscription_id'] == row.id and notice.targets['amount_minor'] == due.amount_minor
        assert notice.targets['unused_from'] == row.ends_at.isoformat()
        assert db.session.get(type(admin), admin.id).unread_notifications == 1

    def test_the_amount_is_what_was_last_paid_with_its_discount(self, env, admin):
        payment(env, env.yearly, 9999, 'in_0', days_ago=465)
        row, due = self.cancelled_yearly(env, paid=5000)
        assert due.amount_minor == pro_rata(5000, row.ends_at, row.renews_at)

    def test_a_refunded_or_other_providers_payment_is_owed_nothing(self, env, admin):
        payment(env, env.yearly, 1, 'in_r', days_ago=1, status='refunded')
        payment(env, env.yearly, 2, 'pp_1', days_ago=1, kind='paypal')
        _, due = self.cancelled_yearly(env, paid=None)
        assert due is None and notices() == []

    def test_with_no_payment_on_record_nothing_is_owed(self, env, admin):
        """Never the offer's price, which would refund a year nobody paid for."""
        _, due = self.cancelled_yearly(env, paid=None)
        assert due is None and notices() == []

    def test_a_payment_from_before_it_began_is_not_for_it(self, env, admin):
        payment(env, env.yearly, 7500, 'in_old', days_ago=400)
        _, due = self.cancelled_yearly(env, paid=None)
        assert due is None

    def test_a_deferred_first_charge_is_owed_nothing(self, env, admin):
        """Bought while a gift ran, the first charge waits for the gift's end. Cancelled before then, nothing was paid.
        """
        row = held(env, env.yearly, 1, renews_at=utcnow() + timedelta(days=20))
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel'):
            assert cancel_subscription(row) == []
        assert notices() == []

    def test_its_first_payment_recorded_just_before_it_counts(self, env, admin):
        row = held(env, env.yearly, 0, renews_at=utcnow() + timedelta(days=365))
        payment(env, env.yearly, 7500, 'in_first', days_ago=0)
        Payment.query.filter_by(provider_reference='in_first').one().created_at = row.created_at - timedelta(minutes=5)
        db.session.commit()
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel'):
            [due] = cancel_subscription(row)
        assert due.amount_minor == pro_rata(7500, row.ends_at, row.renews_at)

    def test_the_cancel_locks_the_row_so_a_second_one_waits(self, env, admin):
        """Two requests at once must not both work out a refund and tell people of it."""
        row = held(env, env.prepaid, 100, reference='inv_1', current_period_end=utcnow() + timedelta(days=265))
        payment(env, env.prepaid, 7500, 'inv_1')
        statements = []

        def seen(conn, cursor, statement, *args):
            statements.append(statement)
        event.listen(db.engine, 'before_cursor_execute', seen)
        try:
            assert post(env, f'/donations/subscriptions/{row.id}/cancel').status_code == 302
        finally:
            event.remove(db.engine, 'before_cursor_execute', seen)
        assert any('FROM member_subscription' in s and 'FOR UPDATE OF member_subscription' in s for s in statements)
        told = sorted(notice.user_id for notice in notices())
        assert told and len(told) == len(set(told))   # each recipient once
        assert post(env, f'/donations/subscriptions/{row.id}/cancel').status_code == 404
        assert sorted(notice.user_id for notice in notices()) == told

    def test_a_prepaid_year_is_owed_to_its_period_end(self, env, admin):
        row = held(env, env.prepaid, 100, reference='inv_1', current_period_end=utcnow() + timedelta(days=265))
        payment(env, env.prepaid, 7500, 'inv_1', days_ago=100)
        [due] = cancel_subscription(row)
        assert due.paid_through == row.current_period_end
        assert due.amount_minor == pro_rata(7500, row.ends_at, row.current_period_end)

    def test_a_monthly_plan_is_owed_nothing(self, env, admin):
        row = held(env, env.monthly, 3, renews_at=utcnow() + timedelta(days=27))
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel'):
            assert cancel_subscription(row) == []
        assert notices() == []

    def test_a_scoped_holder_of_manage_monetization_is_told(self, env, api_baseline):
        treasurer = make_user(api_baseline.instance_local, 'bookkeeper', local=True)
        grant_permission(treasurer, 'manage monetization')
        db.session.commit()
        self.cancelled_yearly(env)
        assert [notice.user_id for notice in notices()] == [treasurer.id]

    def test_a_long_title_is_cut_to_fit(self, env, admin):
        env.member.user_name = 'm' * 200
        db.session.commit()
        self.cancelled_yearly(env)
        [notice] = notices()
        assert len(notice.title) == 150

    def test_the_member_is_told_the_amount(self, env, admin):
        row = held(env, env.prepaid, 100, reference='inv_1', current_period_end=utcnow() + timedelta(days=265))
        payment(env, env.prepaid, 7500, 'inv_1')
        assert post(env, f'/donations/subscriptions/{row.id}/cancel').status_code == 302
        with env.client.session_transaction() as session:
            flashed = [message for _, message in session.get('_flashes', [])]
        amount = money(pro_rata(7500, row.ends_at, row.current_period_end), 'usd')
        assert f'We will refund {amount} for the time you paid for after that.' in flashed

    def test_a_monthly_member_is_told_of_no_refund(self, env, admin):
        row = held(env, env.monthly, 3, renews_at=utcnow() + timedelta(days=27))
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel'):
            assert post(env, f'/donations/subscriptions/{row.id}/cancel').status_code == 302
        with env.client.session_transaction() as session:
            flashed = [message for _, message in session.get('_flashes', [])]
        assert not any('refund' in message for message in flashed)


class TestRefundDue:
    def row(self, env, offer, **values):
        return MemberSubscription(user_id=env.member.id, offer_id=offer.id, provider_kind=offer.provider_kind,
                                  provider_reference='sub_x', status='active', created_at=utcnow() - timedelta(days=10),
                                  **values)

    def test_no_offer_or_not_yearly_or_not_cancelled_is_owed_nothing(self, env):
        soon, later = utcnow() + timedelta(days=5), utcnow() + timedelta(days=200)
        assert refund_due(self.row(env, env.yearly, ends_at=soon, renews_at=later), None) is None
        assert refund_due(self.row(env, env.monthly, ends_at=soon, renews_at=later), env.monthly) is None
        assert refund_due(self.row(env, env.yearly, renews_at=later), env.yearly) is None

    def test_nothing_paid_through_or_nothing_left_is_owed_nothing(self, env):
        soon = utcnow() + timedelta(days=5)
        assert refund_due(self.row(env, env.yearly, ends_at=soon), env.yearly) is None
        assert refund_due(self.row(env, env.yearly, ends_at=soon, renews_at=soon), env.yearly) is None

    def test_a_payment_of_nothing_is_owed_nothing(self, env):
        payment(env, env.yearly, 0, 'in_free', days_ago=5)
        row = self.row(env, env.yearly, ends_at=utcnow() + timedelta(days=5), renews_at=utcnow() + timedelta(days=200))
        assert refund_due(row, env.yearly) is None

    def test_less_than_a_cent_is_owed_nothing(self, env):
        payment(env, env.yearly, 7500, 'in_1', days_ago=5)
        later = utcnow() + timedelta(days=200)
        row = self.row(env, env.yearly, ends_at=later - timedelta(seconds=1), renews_at=later)
        assert refund_due(row, env.yearly) is None

    def test_never_more_than_the_year(self, env):
        payment(env, env.yearly, 7500, 'in_1', days_ago=5)
        later = utcnow() + timedelta(days=200)
        row = self.row(env, env.yearly, ends_at=later - timedelta(days=800), renews_at=later)
        assert refund_due(row, env.yearly).amount_minor == 7500


class TestAFirstChargeThatWaits:
    """A plan bought while time is held is first charged when that time runs out. The time is checked again when the plan
    starts, as the checkout may have been opened before the old plan was cancelled for its refund.
    """

    def yearly(self, env, days=335):
        row = held(env, env.yearly, 365 - days, renews_at=utcnow() + timedelta(days=days))
        payment(env, env.yearly, 7500, 'in_1', days_ago=365 - days)
        return row

    def finishes(self, env, first_charge, *paid):
        apply_event('stripe', 'evt_new', [*paid, SubscriptionStarted('sub_2', env.member.id, env.monthly.id,
                                                                     renews_at=first_charge)])
        return MemberSubscription.query.filter_by(provider_reference='sub_2').one()

    def test_time_refunded_since_gives_nothing_free(self, env, told):
        old = self.yearly(env)
        first_charge = first_charge_after(env.member, env.monthly)
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.cancel'):
            assert cancel_subscription(old)[0].amount_minor > 6000
        assert self.finishes(env, first_charge).status == 'mismatch'
        assert old.status == 'active' and old.ends_at < utcnow() + timedelta(days=32)
        told.assert_called_once_with('stripe', 'sub_2')

    def test_time_still_held_lets_it_start(self, env, told):
        old = self.yearly(env)
        assert self.finishes(env, first_charge_after(env.member, env.monthly)).status == 'active'
        assert old.status == 'ended'
        told.assert_called_once_with('stripe', 'sub_1')

    def test_the_48_hours_stripe_asks_for_are_no_fault(self, env):
        self.yearly(env, days=1)
        assert self.finishes(env, utcnow() + timedelta(hours=48)).status == 'active'

    def test_one_paid_for_now_is_never_held_to_it(self, env):
        assert self.finishes(env, utcnow() + timedelta(days=30),
                             Paid('in_2', 666, 'usd', env.member.id, env.monthly.id)).status == 'active'

    @pytest.mark.parametrize('cancelled_since, status', [(False, 'active'), (True, 'mismatch')])
    def test_a_start_reported_twice_is_decided_once(self, env, told, cancelled_since, status):
        old = self.yearly(env)
        first_charge = first_charge_after(env.member, env.monthly)
        if cancelled_since:
            old.renews_at = old.ends_at = utcnow() + timedelta(days=30)
            db.session.commit()
        self.finishes(env, first_charge)
        told.reset_mock()
        apply_event('stripe', 'evt_again', [SubscriptionStarted('sub_2', env.member.id, env.monthly.id, renews_at=first_charge)])
        assert MemberSubscription.query.filter_by(provider_reference='sub_2').one().status == status
        assert old.status == ('active' if cancelled_since else 'ended')
        assert [call.args for call in told.call_args_list] == ([('stripe', 'sub_2')] if cancelled_since else [])

    def test_a_plan_that_costs_nothing_starts(self, env):
        env.monthly.amount_minor = 0
        db.session.commit()
        assert self.finishes(env, utcnow() + timedelta(days=30)).status == 'active'

    def test_a_cancellation_made_at_the_same_moment_is_waited_for(self, env, told):
        """The rows are locked, and read again once they are: what was loaded before the lock may be out of date."""
        old = self.yearly(env)
        first_charge = first_charge_after(env.member, env.monthly)
        end = utcnow() + timedelta(days=30)
        statements = []

        def note(_connection, _cursor, statement, *_rest):
            statements.append(statement)

        db.session.execute(db.update(MemberSubscription).where(MemberSubscription.id == old.id).values(ends_at=end)
                           .execution_options(synchronize_session=False))
        assert old.ends_at is None
        event.listen(db.engine, 'before_cursor_execute', note)
        try:
            assert self.finishes(env, first_charge).status == 'mismatch'
        finally:
            event.remove(db.engine, 'before_cursor_execute', note)
        assert any('FROM member_subscription' in ' '.join(sql.split()) and 'FOR UPDATE' in sql for sql in statements)

    def test_a_start_reported_twice_at_once_is_not_cancelled(self, env, told):
        """The other report is done while this one waits for the lock: the plan has started, and the old one ended."""
        old = self.yearly(env)
        first_charge = first_charge_after(env.member, env.monthly)
        old_id, member_id, offer_id, done = old.id, env.member.id, env.monthly.id, []

        def the_other_report(connection, _cursor, statement, *_rest):
            if 'FOR UPDATE' in statement and not done:
                done.append(statement)
                connection.execute(db.update(MemberSubscription).where(MemberSubscription.id == old_id)
                                   .values(status='ended'))
                connection.execute(db.insert(MemberSubscription).values(
                    user_id=member_id, offer_id=offer_id, provider_kind='stripe', provider_reference='sub_2',
                    status='active', renews_at=first_charge, created_at=utcnow()))

        event.listen(db.engine, 'before_cursor_execute', the_other_report)
        try:
            assert self.finishes(env, first_charge).status == 'active'
        finally:
            event.remove(db.engine, 'before_cursor_execute', the_other_report)
        assert done
        told.assert_not_called()
