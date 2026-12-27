"""/donations: what is on offer there, paying, coming back from the provider, and stopping paying."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import stripe
from flask import current_app, g, session as flask_session
from flask_wtf.csrf import generate_csrf

from app import db
from app.constants import DONOR_WHILE_SUBSCRIBED
from app.models import Site, SiteDomain, utcnow
from app.tables.payments import MemberSubscription, Offer, OfferDomain, Payment, PromoCode, PromoCodeUse
from app.payments.core import apply_event
from app.payments.errors import ProviderError
from app.payments.events import Paid
from app.payments.offers import money
from app.storefront import clear_domain_cache
from tests.factories import make_user, pay_link


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    """A site with Stripe configured and one monthly offer, and two members."""
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    monkeypatch.setitem(current_app.config, 'STRIPE_SECRET_KEY', 'sk_test')
    offer = Offer(provider_kind='stripe', kind='subscription', title='A small amount', offer_group='tiers',
                  provider_price_id='price_small', amount_minor=500, currency='usd', interval='month', grants_donor=True)
    db.session.add(offer)
    member = make_user(api_baseline.instance_local, 'member', local=True)
    other = make_user(api_baseline.instance_local, 'other', local=True)
    db.session.commit()
    return SimpleNamespace(app=app, client=app.test_client(), member=member, other=other, offer=offer)


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def post(env, path, **data):
    """POST with a valid CSRF token."""
    with env.app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with env.client.session_transaction() as session:
        session['csrf_token'] = raw
    return env.client.post(path, data={'csrf_token': token, **data})


def subscribe(member, reference='sub_1', offer=None):
    row = MemberSubscription(user_id=member.id, offer_id=offer.id if offer else None, provider_kind='stripe',
                             provider_reference=reference, status='active')
    db.session.add(row)
    member.donor_until = DONOR_WHILE_SUBSCRIBED
    db.session.commit()
    return row


def a_link(title='Our Ko-fi', url='https://ko-fi.example/us', **values):
    link = Offer(provider_kind='link', kind='link', title=title, offer_group='links', url=url, **values)
    db.session.add(link)
    db.session.commit()
    return link


def public_site():
    db.session.get(Site, 1).private_instance = False
    db.session.commit()


class TestLinks:
    def test_a_link_is_shown_with_no_stripe_at_all(self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'STRIPE_SECRET_KEY', '')
        a_link()
        login(env.client, env.member)
        body = env.client.get('/donations').get_data(as_text=True)
        assert 'Our Ko-fi' in body and 'href="https://ko-fi.example/us"' in body

    def test_a_link_tells_the_other_site_nothing_about_this_one(self, env):
        a_link()
        login(env.client, env.member)
        assert 'rel="noopener noreferrer nofollow"' in env.client.get('/donations').get_data(as_text=True)

    def test_a_link_nobody_is_offered_is_not_shown(self, env):
        a_link(active=False)
        login(env.client, env.member)
        assert b'Our Ko-fi' not in env.client.get('/donations').data

    def test_a_link_leads_the_menu_there(self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'STRIPE_SECRET_KEY', '')
        a_link()
        login(env.client, env.member)
        assert b'href="/donations"' in env.client.get('/keyboard_shortcuts').data


class TestStrangers:
    def test_a_private_site_asks_them_to_log_in(self, env):
        db.session.get(Site, 1).private_instance = True
        db.session.commit()
        response = env.client.get('/donations')
        assert response.status_code == 302 and '/auth/login' in response.headers['Location']

    def test_a_public_site_shows_them_the_page(self, env):
        public_site()
        a_link()
        body = env.client.get('/donations').get_data(as_text=True)
        assert 'Our Ko-fi' in body and 'Your payments' not in body

    def test_a_subscription_asks_them_to_log_in_first(self, env):
        public_site()
        body = env.client.get('/donations').get_data(as_text=True)
        assert 'Log in to donate regularly' in body and f'/donations/checkout/{env.offer.id}' not in body

    def test_a_code_left_in_the_browser_takes_nothing_off_a_guests_gift(self, env):
        """Codes are an account's: one a member left in the session is no discount for a guest who gives from that
        browser.
        """
        public_site()
        env.offer.kind, env.offer.interval = 'donation', None
        db.session.add(PromoCode(code='twenty', kind='percent', percent=20))
        db.session.commit()
        with env.client.session_transaction() as session:
            session['discount_code'] = 'twenty'
        with patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='https://stripe.test/c')) as create, \
                patch('stripe.Coupon.create') as coupon:
            env.client.post(f'/donations/checkout/{env.offer.id}')
        assert create.called and not coupon.called and 'discounts' not in create.call_args.kwargs
        assert PromoCodeUse.query.count() == 0

    def test_a_one_off_can_be_given_with_no_account_and_no_token(self, env):
        public_site()
        env.offer.kind = 'donation'
        env.offer.interval = None
        db.session.commit()
        assert f'/donations/checkout/{env.offer.id}'.encode() in env.client.get('/donations').data
        with patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='https://stripe.test/c')) as create:
            response = env.client.post(f'/donations/checkout/{env.offer.id}')
        assert response.status_code == 200 and pay_link(response) == 'https://stripe.test/c'
        params = create.call_args.kwargs
        assert 'client_reference_id' not in params
        assert params['customer'] is None and params['customer_email'] is None
        assert params['mode'] == 'payment' and params['metadata'] == {'offer_id': str(env.offer.id)}

    def test_a_refusal_is_explained_on_the_page(self, env):
        public_site()
        env.offer.kind = 'donation'
        db.session.commit()
        with patch('stripe.checkout.Session.create', side_effect=stripe.APIConnectionError('down')):
            response = env.client.post(f'/donations/checkout/{env.offer.id}')
        assert response.status_code == 503 and b'unavailable at the moment' in response.data

    def test_a_subscription_cannot_be_checked_out_without_an_account(self, env):
        public_site()
        with patch('stripe.checkout.Session.create') as create:
            response = env.client.post(f'/donations/checkout/{env.offer.id}')
        assert response.status_code == 302 and '/auth/login' in response.headers['Location']
        assert not create.called

    def test_a_private_site_takes_nothing_from_them(self, env):
        db.session.get(Site, 1).private_instance = True
        env.offer.kind = 'donation'
        db.session.commit()
        with patch('stripe.checkout.Session.create') as create:
            response = env.client.post(f'/donations/checkout/{env.offer.id}')
        assert response.status_code == 302 and not create.called

    def test_coming_back_needs_no_account(self, env):
        public_site()
        response = env.client.get('/donations/return/success')
        assert response.status_code == 200 and b'Thank you' in response.data
        assert b'donations page' not in response.data

    def test_a_guests_donation_is_recorded_with_no_account(self, env):
        apply_event('stripe', 'evt_1', [Paid('pi_1', 500, 'usd', None, env.offer.id)])
        row = Payment.query.one()
        assert row.user_id is None and row.offer_id == env.offer.id


class TestThePage:
    def test_a_member_is_offered_the_plans_with_the_amount(self, env):
        login(env.client, env.member)
        response = env.client.get('/donations')
        assert response.status_code == 200
        assert b'A small amount' in response.data and b'$5.00' in response.data and b'month' in response.data

    def test_every_offer_is_listed_in_its_group(self, env):
        db.session.add(Offer(provider_kind='stripe', kind='subscription', title='A larger amount', offer_group='tiers',
                             provider_price_id='price_big', amount_minor=1000, currency='usd', interval='month'))
        db.session.commit()
        login(env.client, env.member)
        body = env.client.get('/donations').data
        assert b'A small amount' in body and b'A larger amount' in body

    def test_an_inactive_offer_is_not_offered(self, env):
        env.offer.active = False
        db.session.commit()
        login(env.client, env.member)
        assert env.client.get('/donations').status_code == 404

    def test_no_stripe_means_no_offers(self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'STRIPE_SECRET_KEY', '')
        login(env.client, env.member)
        assert env.client.get('/donations').status_code == 404

    def test_a_legacy_offer_shows_no_amount(self, env):
        env.offer.amount_minor = None
        db.session.commit()
        login(env.client, env.member)
        assert b'$' not in env.client.get('/donations').data.split(b'A small amount')[1].split(b'</form>')[0]

    def test_a_subscriber_is_shown_how_to_stop_with_nothing_on_offer(self, env):
        env.offer.active = False
        subscribe(env.member, offer=env.offer)
        login(env.client, env.member)
        response = env.client.get('/donations')
        assert response.status_code == 200
        assert b'Cancel regular donation' in response.data and b'A small amount' in response.data

    def test_a_plan_you_are_on_is_not_offered_again(self, env):
        subscribe(env.member, offer=env.offer)
        db.session.add(Offer(provider_kind='stripe', kind='subscription', title='A larger amount', offer_group='tiers',
                             provider_price_id='price_big', amount_minor=1000, currency='usd', interval='month'))
        db.session.commit()
        login(env.client, env.member)
        body = env.client.get('/donations').data
        assert b'A larger amount' in body
        assert f'/donations/checkout/{env.offer.id}"'.encode() not in body

    def test_a_migrated_subscription_has_a_plain_name(self, env):
        subscribe(env.member)
        login(env.client, env.member)
        assert b'Regular donation' in env.client.get('/donations').data

    def test_only_somebody_with_a_customer_can_update_a_card(self, env):
        subscribe(env.member)
        login(env.client, env.member)
        assert b'Update credit card' not in env.client.get('/donations').data
        env.member.stripe_customer_id = 'cus_1'
        db.session.commit()
        assert b'Update credit card' in env.client.get('/donations').data

    def test_a_member_sees_only_their_own_payments(self, env):
        for user, amount, reference in ((env.member, 500, 'mine'), (env.other, 900, 'theirs')):
            db.session.add(Payment(user_id=user.id, offer_id=env.offer.id, provider_kind='stripe',
                                   provider_reference=reference, amount_minor=amount, currency='usd', status='paid'))
        db.session.commit()
        login(env.client, env.member)
        history = env.client.get('/user/settings/subscription').data.split(b'Your payments')[1]
        assert b'$5.00' in history and b'$9.00' not in history


class TestDomains:
    def test_an_offer_on_another_domain_is_not_offered_here(self, env, app):
        other = SiteDomain(domain='sister.example', scheme='https')
        db.session.add(other)
        db.session.commit()
        db.session.add(OfferDomain(offer_id=env.offer.id, site_domain_id=other.id))
        db.session.commit()
        login(env.client, env.member)
        with patch('stripe.checkout.Session.create') as create:
            assert post(env, f'/donations/checkout/{env.offer.id}').status_code == 404
        assert not create.called
        assert env.client.get('/donations').status_code == 404


    def test_a_sister_domain_is_where_the_provider_sends_the_member_back(self, env):
        db.session.add(SiteDomain(domain='sister.example', scheme='https'))
        db.session.commit()
        clear_domain_cache()
        with env.client.session_transaction(base_url='https://sister.example') as session:
            session['_user_id'] = str(env.member.id)
            session['_fresh'] = True
            with env.app.test_request_context():
                token = generate_csrf()
                session['csrf_token'] = flask_session['csrf_token']
        with patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='https://s')) as create:
            env.client.post(f'/donations/checkout/{env.offer.id}', base_url='https://sister.example',
                            data={'csrf_token': token})
        clear_domain_cache()
        assert create.call_args.kwargs['success_url'].startswith('https://sister.example/')


class TestCheckout:
    def test_it_goes_to_the_provider(self, env):
        login(env.client, env.member)
        with patch('stripe.checkout.Session.create', return_value=SimpleNamespace(url='https://stripe.test/c')) as create:
            response = post(env, f'/donations/checkout/{env.offer.id}')
        assert response.status_code == 200 and pay_link(response) == 'https://stripe.test/c'
        assert create.call_args.kwargs['success_url'].endswith('/donations/return/success')
        assert create.call_args.kwargs['cancel_url'].endswith('/donations/return/failure')

    def test_a_refusal_is_explained(self, env):
        login(env.client, env.member)
        with patch('stripe.checkout.Session.create', side_effect=stripe.APIConnectionError('down')):
            response = post(env, f'/donations/checkout/{env.offer.id}')
        assert response.status_code == 503 and b'unavailable at the moment' in response.data

    def test_a_refusal_is_titled_for_the_payment_not_the_plans(self, env):
        """A member who pressed Pay is not looking at the plans; the page says what failed."""
        login(env.client, env.member)
        with patch('stripe.checkout.Session.create', side_effect=stripe.APIConnectionError('down')):
            page = post(env, f'/donations/checkout/{env.offer.id}').get_data(as_text=True)
        assert '<h1>Payment unavailable</h1>' in page and '<h1>Donation plans</h1>' not in page

    def test_a_refusal_is_logged_with_its_reason(self, env):
        """The member sees only that the provider is unavailable; the log says why, for whoever runs the site."""
        login(env.client, env.member)
        with patch('app.payments.adapters.stripe_adapter.StripeAdapter.checkout',
                   side_effect=ProviderError('BTCPay refused: 403')), \
                patch.object(env.app.logger, 'warning') as warning:
            assert post(env, f'/donations/checkout/{env.offer.id}').status_code == 503
        logged = ' '.join(str(arg) for call in warning.call_args_list for arg in call.args)
        assert 'BTCPay refused: 403' in logged and f'offer {env.offer.id}' in logged

    def test_an_unknown_offer_is_not_found(self, env):
        login(env.client, env.member)
        assert post(env, '/donations/checkout/987654').status_code == 404

    def test_it_needs_csrf(self, env):
        login(env.client, env.member)
        with patch('stripe.checkout.Session.create') as create:
            assert env.client.post(f'/donations/checkout/{env.offer.id}').status_code == 400
        assert not create.called

    def test_a_get_is_refused(self, env):
        login(env.client, env.member)
        assert env.client.get(f'/donations/checkout/{env.offer.id}').status_code == 405

    def test_a_link_is_not_checked_out(self, env):
        link = a_link()
        login(env.client, env.member)
        assert post(env, f'/donations/checkout/{link.id}').status_code == 404

    def test_coming_back_grants_nothing(self, env):
        login(env.client, env.member)
        response = env.client.get('/donations/return/success')
        assert response.status_code == 200 and b'as soon as the payment is confirmed' in response.data
        assert env.member.donor_until is None and MemberSubscription.query.count() == 0

    def test_a_failed_return_says_so(self, env):
        login(env.client, env.member)
        page = env.client.get('/donations/return/failure').get_data(as_text=True)
        assert 'Payment not completed' in page and 'Nothing has changed on your account.' in page
        assert 'Log in to try again' not in page   # already signed in: that is for somebody joining

    def test_a_checkout_begun_before_this_release_comes_back(self, env):
        login(env.client, env.member)
        response = env.client.get('/stripe_result/success')
        assert response.status_code == 302 and response.headers['Location'].endswith('/donations/return/success')

    def test_any_other_return_is_not_found(self, env):
        login(env.client, env.member)
        assert env.client.get('/donations/return/other').status_code == 404


class TestCancelling:
    def test_your_own_is_cancelled_at_the_provider_then_here(self, env):
        row = subscribe(env.member, offer=env.offer)
        login(env.client, env.member)
        with patch('stripe.Subscription.cancel') as cancel:
            response = post(env, f'/donations/subscriptions/{row.id}/cancel')
        assert response.status_code == 302
        cancel.assert_called_once_with('sub_1', api_key='sk_test')
        # Charged no more, and what was paid for runs to the end of its month.
        assert row.status == 'active' and row.ends_at > utcnow() and env.member.is_donor()

    def test_a_provider_refusal_changes_nothing(self, env):
        row = subscribe(env.member, offer=env.offer)
        login(env.client, env.member)
        with patch('stripe.Subscription.cancel', side_effect=stripe.APIConnectionError('down')):
            response = post(env, f'/donations/subscriptions/{row.id}/cancel')
        assert response.status_code == 302
        assert row.status == 'active' and env.member.is_donor()

    def test_somebody_elses_is_not_found(self, env):
        row = subscribe(env.other)
        login(env.client, env.member)
        with patch('stripe.Subscription.cancel') as cancel:
            assert post(env, f'/donations/subscriptions/{row.id}/cancel').status_code == 404
        assert not cancel.called and row.status == 'active'

    def test_one_already_ended_is_not_found(self, env):
        row = subscribe(env.member)
        row.status = 'ended'
        db.session.commit()
        login(env.client, env.member)
        assert post(env, f'/donations/subscriptions/{row.id}/cancel').status_code == 404

    def test_a_get_cancels_nothing(self, env):
        row = subscribe(env.member)
        login(env.client, env.member)
        assert env.client.get(f'/donations/subscriptions/{row.id}/cancel').status_code == 405
        assert row.status == 'active'

    def test_the_old_get_address_is_gone(self, env):
        row = subscribe(env.member)
        login(env.client, env.member)
        assert env.client.get(f'/plan_unsubscribe/{env.member.id}/sub_1').status_code == 404
        assert row.status == 'active'


class TestTheBillingPortal:
    def test_a_donor_is_taken_there(self, env):
        env.member.stripe_customer_id = 'cus_1'
        db.session.commit()
        login(env.client, env.member)
        with patch('stripe.billing_portal.Session.create', return_value=SimpleNamespace(url='https://portal')):
            response = post(env, '/donations/billing')
        assert response.headers['Location'] == 'https://portal'

    def test_somebody_who_has_never_donated_is_not(self, env):
        login(env.client, env.member)
        with patch('stripe.billing_portal.Session.create') as create:
            response = post(env, '/donations/billing')
        assert response.headers['Location'].endswith('/donations') and not create.called

    def test_a_refusal_is_not_a_crash(self, env):
        env.member.stripe_customer_id = 'cus_1'
        db.session.commit()
        login(env.client, env.member)
        with patch('stripe.billing_portal.Session.create', side_effect=stripe.APIConnectionError('down')):
            response = post(env, '/donations/billing')
        assert response.headers['Location'].endswith('/donations')


class TestMoney:
    @pytest.mark.parametrize('amount, currency, shown', [(500, 'usd', '$5.00'), (500, 'jpy', '¥500')], ids=['usd', 'jpy'])
    def test_a_currency_keeps_its_own_decimals(self, app, amount, currency, shown):
        with app.test_request_context():
            assert money(amount, currency) == shown
