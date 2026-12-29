"""A tier's sign-up domain: whoever joins with the tier gets their account on that domain, whichever domain the form is
on (app/payments/signup_domain.py), and a payment left unfinished goes on from any of them."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import current_app, g, session as flask_session
from flask_wtf.csrf import generate_csrf
from sqlalchemy import inspect

from app import db
from app.auth.oauth_util import finalize_user_login
from app.auth.util import is_country_blocked
from app.models import Site, SiteDomain, User, UserRegistration
from app.payments.core import apply_event
from app.payments.events import Paid, SubscriptionEnded, SubscriptionStarted
from app.payments.gifts import REFERRAL_BENEFIT_SETTING, default_referral_benefit, sold_on
from app.payments.registration import registration_tiers
from app.payments.signup_domain import account_domain, signup_domain, signup_fault
from app.referral import GENERATORS_SETTING, generate_code
from app.storefront import clear_domain_cache, domain_by_id
from app.tables.payments import MemberSubscription, Offer, OfferDomain, PromoCode
from app.utils import approval_required, set_setting
from tests.factories import make_community, make_user, pay_link
from tests.test_modern_ui import configure
from tests.two_domains import FIRST, request_on

CLUB = 'club.example'
CHECKOUT = 'https://checkout.example/session'
FORM = {'user_name': 'joiner', 'hp_field': '', 'real_email': 'joiner@example.com', 'password': 'a-good-password',
        'password2': 'a-good-password', 'timezone': 'UTC', 'submit': 'Register'}


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    """The primary domain sells `basic`, its own, and `gold`, whose accounts belong to the club."""
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    site.registration_mode = 'Open'
    monkeypatch.setitem(current_app.config, 'STRIPE_SECRET_KEY', 'sk_test')
    monkeypatch.setitem(current_app.config, 'WTF_CSRF_ENABLED', True)   # the forms render their token only with it on
    basic, gold = (Offer(provider_kind='stripe', kind='subscription', title=title, offer_group='tiers', position=position,
                         provider_price_id=f'price_{title}', amount_minor=amount, currency='usd', interval='month')
                   for title, amount, position in (('Basic', 500, 1), ('Gold', 5000, 2)))
    db.session.add_all([basic, gold])
    db.session.flush()
    first = SiteDomain(domain=FIRST, scheme='https', federates=True, is_primary=True, paid_membership=True,
                       registration_offer_id=basic.id)
    club = SiteDomain(domain=CLUB, scheme='https', federates=True, paid_membership=True, registration_offer_id=gold.id)
    db.session.add_all([first, club])
    db.session.flush()
    gold.signup_domain_id = club.id
    db.session.commit()
    clear_domain_cache()
    yield SimpleNamespace(app=app, client=app.test_client(), basic=basic, gold=gold, first=first, club=club,
                          baseline=api_baseline)
    clear_domain_cache()


@pytest.fixture(autouse=True)
def no_captcha():
    with patch('app.auth.forms.captcha_enabled', return_value=False):
        yield


@pytest.fixture
def provider():
    with patch('app.payments.adapters.stripe_adapter.StripeAdapter.checkout', return_value=CHECKOUT) as checkout:
        yield checkout


@pytest.fixture(params=['classic', 'modern'])
def look(request, env):
    if request.param == 'modern':
        configure(default_ui='modern', offer_modern_ui=True)


def post(env, client, path, host, data):
    """POST a form to `host` with a token `client` holds there. One token per test, as the shared app context keeps it."""
    if not hasattr(env, 'token'):
        with env.app.test_request_context():
            env.token, env.raw_token = generate_csrf(), flask_session['csrf_token']
    with client.session_transaction(base_url=f'https://{host}') as session:
        session['csrf_token'] = env.raw_token
    return client.post(path, data={'csrf_token': env.token, **data}, base_url=f'https://{host}')


def register(env, host=FIRST, **overrides):
    return post(env, env.client, '/auth/register', host, {**FORM, **overrides})


def log_in(env, name, host=FIRST):
    return post(env, env.client, '/auth/login', host, {'user_name': name, 'password': FORM['password'], 'submit': 'Log In'})


def joiner() -> User | None:
    db.session.expire_all()
    return User.query.filter_by(user_name='joiner').first()


def save(domain=None, **values):
    """Change `domain`'s configuration, or commit what the test changed."""
    for name, value in values.items():
        setattr(domain.config() if isinstance(domain, SiteDomain) else domain, name, value)
    db.session.commit()
    clear_domain_cache()


def an_onion(env) -> SiteDomain:
    onion = SiteDomain(domain='abc.onion', scheme='http', federates=False, is_onion=True, paid_membership=True,
                       registration_offer_id=env.basic.id)
    db.session.add(onion)
    save()
    return onion


class TestJoining:
    def test_the_account_belongs_to_the_tiers_domain(self, env, provider):
        assert pay_link(register(env, tier=env.gold.id)) == CHECKOUT
        user = joiner()
        assert (user.site_domain_id, user.instance_id) == (env.club.id, env.club.instance_id)
        assert user.pending_offer_id == env.gold.id and provider.call_args.args[0].id == env.gold.id

    @pytest.mark.parametrize('host, tier, home', [(FIRST, 'basic', 'first'), (FIRST, None, 'first'), (CLUB, 'gold', 'club'),
                                                  (CLUB, None, 'club'), (CLUB, 'basic', 'club')])
    def test_any_other_tier_is_for_the_domain_joined_on(self, env, provider, host, tier, home):
        register(env, host, **({'tier': getattr(env, tier).id} if tier else {}))
        assert joiner().site_domain_id == getattr(env, home).id

    def test_paying_admits_and_a_lapse_locks_it(self, env, provider):
        """Lapsing follows the home domain, so the club has to charge for the tier that puts accounts there."""
        register(env, tier=env.gold.id)
        user = joiner()
        with patch('app.payments.core._welcome'):
            apply_event('stripe', 'evt_1', [Paid(reference='in_1', amount_minor=5000, currency='usd', user_id=user.id,
                                                 offer_id=env.gold.id),
                                            SubscriptionStarted(reference='sub_1', user_id=user.id, offer_id=env.gold.id)])
        assert joiner().registration_pending_since is None and joiner().access_lapsed_at is None
        with patch('app.payments.core.cancel_at_provider'):
            apply_event('stripe', 'evt_2', [SubscriptionEnded(reference='sub_1')])
        assert joiner().access_lapsed_at is not None

    def test_the_form_says_where_the_account_is_made(self, env, look):
        body = env.client.get('/auth/register', base_url=f'https://{FIRST}').get_data(as_text=True)
        assert f'followed by @{CLUB}' in body and f'followed by @{FIRST}' not in body
        assert 'followed by @' not in env.client.get('/auth/register', base_url=f'https://{CLUB}').get_data(as_text=True)

    def test_the_page_before_paying_shows_the_address(self, env, provider, look):
        assert f'joiner@{CLUB}' in register(env, tier=env.gold.id).get_data(as_text=True)

    def test_the_browser_comes_back_to_the_accounts_domain(self, env, provider):
        register(env, tier=env.gold.id)
        assert provider.call_args.args[2:4] == (f'https://{CLUB}/donations/return/success',
                                                f'https://{CLUB}/donations/return/failure')

    def test_the_verification_mail_names_the_account(self, env, provider):
        from app.email import send_verification_email
        register(env, tier=env.gold.id)
        with patch('app.email.send_email') as mail, env.app.test_request_context(base_url=f'https://{FIRST}'):
            send_verification_email(joiner())
        for body in ('text_body', 'html_body'):
            assert f'joiner@{CLUB}' in mail.call_args.kwargs[body] and f'https://{CLUB}/auth/verify' in \
                mail.call_args.kwargs[body]


class TestTheName:
    def taken(self, env, domain, kind='user'):
        if kind == 'community':
            make_community('joiner').site_domain_id = domain.id
        else:
            user = make_user(env.baseline.instance_local, 'joiner', local=True)
            user.email, user.site_domain_id = 'another@example.com', domain.id
        db.session.commit()

    @pytest.mark.parametrize('kind', ['user', 'community'])
    def test_it_must_be_free_where_the_account_is_made(self, env, provider, kind):
        self.taken(env, env.club, kind)
        register(env, tier=env.gold.id)
        assert not provider.called and User.query.filter_by(email=FORM['real_email']).first() is None

    @pytest.mark.parametrize('kind', ['user', 'community'])
    def test_one_taken_here_alone_is_free_there(self, env, provider, kind):
        self.taken(env, env.first, kind)
        register(env, tier=env.gold.id)
        assert User.query.filter_by(email=FORM['real_email']).one().site_domain_id == env.club.id

    def test_with_a_code_it_is_asked_where_the_code_puts_the_account(self, env, provider):
        db.session.add_all([PromoCode(code='gift-gold', kind='gift', offer_id=env.gold.id, periods=1),
                            PromoCode(code='ten-off', kind='percent', percent=10)])
        self.taken(env, env.club)
        for code in ('gift-gold', 'ten-off'):
            page = register(env, tier=env.gold.id, question=code).get_data(as_text=True)
            assert 'An account with this user name already exists.' in page
        assert User.query.filter_by(email=FORM['real_email']).first() is None and not provider.called


    def test_with_a_code_spaces_around_a_taken_name_do_not_free_it(self, env, provider):
        db.session.add(PromoCode(code='gift-gold', kind='gift', offer_id=env.gold.id, periods=1))
        self.taken(env, env.club)
        page = register(env, tier=env.gold.id, question='gift-gold', user_name=' joiner ').get_data(as_text=True)
        assert 'An account with this user name already exists.' in page


class TestCodes:
    def test_a_gift_of_the_tier_puts_the_account_there_too(self, env, provider):
        db.session.add(PromoCode(code='gift-gold', kind='gift', offer_id=env.gold.id, periods=1))
        db.session.commit()
        with patch('app.auth.util.mail_new_account'):
            register(env, tier=env.basic.id, question='gift-gold')   # the code's tier counts, not the one chosen
        user = joiner()
        assert user.site_domain_id == env.club.id and not provider.called
        assert MemberSubscription.query.filter_by(user_id=user.id).one().offer_id == env.gold.id
        with env.client.session_transaction(base_url=f'https://{FIRST}') as session:
            assert any(f'joiner@{CLUB}' in message for _category, message in session['_flashes'])

    def test_a_gift_of_another_tier_leaves_it_here(self, env, provider):
        db.session.add(PromoCode(code='gift-basic', kind='gift', offer_id=env.basic.id, periods=1))
        db.session.commit()
        with patch('app.auth.util.mail_new_account'):
            register(env, tier=env.gold.id, question='gift-basic')
        assert joiner().site_domain_id == env.first.id

    def test_a_gift_is_refused_while_the_club_takes_nobody(self, env, provider):
        code = PromoCode(code='gift-gold', kind='gift', offer_id=env.gold.id, periods=1)
        db.session.add(code)
        save(env.club, registration_mode='Closed')
        assert not sold_on(code, domain_by_id(env.first.id))
        register(env, question='gift-gold')
        assert joiner() is None

    def test_a_discount_is_taken_off_there(self, env, provider):
        db.session.add(PromoCode(code='ten-off', kind='percent', percent=10))
        db.session.commit()
        register(env, tier=env.gold.id, question='ten-off')
        assert joiner().site_domain_id == env.club.id and provider.call_args.kwargs['discount'].code == 'ten-off'

    @pytest.fixture
    def referrer(self, env):
        env.first.registration_mode = 'ReferralCode'
        set_setting(GENERATORS_SETTING, 'all')
        discount = PromoCode(code='ten-off', kind='percent', percent=10)
        db.session.add(discount)
        db.session.flush()
        set_setting(REFERRAL_BENEFIT_SETTING, {'kind': 'discount', 'discount_id': discount.id})
        user = make_user(env.baseline.instance_local, 'referrer', local=True)
        user.verified, user.site_domain_id = True, env.first.id
        db.session.flush()
        with request_on(env.app, domain_by_id(env.first.id)):
            generate_code(user)
        save()
        return user

    def test_a_referral_code_admits_to_the_domain_it_is_used_on(self, env, provider, referrer):
        register(env, tier=env.gold.id, question=referrer.referral_code)
        assert joiner() is None and not provider.called
        register(env, tier=env.basic.id, question=referrer.referral_code)
        assert joiner().site_domain_id == env.first.id

    def test_so_it_never_gives_a_tier_of_another_domain(self, env):
        save(env.basic, amount_minor=9000)   # gold is the cheapest now
        assert default_referral_benefit(domain_by_id(env.first.id)).offer.id == env.basic.id
        assert default_referral_benefit(domain_by_id(env.club.id)).offer.id == env.gold.id


class TestWhenTheDomainCannotTakeTheAccount:
    """The tier is not offered on other domains, and nobody gets an account somewhere else instead."""

    @pytest.fixture(params=['closed', 'free', 'other group', 'not sold', 'not federating', 'onion', 'no offer'])
    def broken(self, env, request):
        if request.param == 'closed':
            env.club.registration_mode = 'Closed'
        elif request.param == 'free':
            env.club.paid_membership = False
        elif request.param == 'other group':
            other = Offer(provider_kind='stripe', kind='subscription', title='Other', offer_group='other', currency='usd',
                          provider_price_id='price_o', amount_minor=100, interval='month', signup_domain_id=None)
            db.session.add(other)
            db.session.flush()
            env.club.registration_offer_id = other.id
        elif request.param == 'not sold':
            db.session.add(OfferDomain(offer_id=env.gold.id, site_domain_id=env.first.id))
        elif request.param == 'not federating':
            env.club.federates = False
        elif request.param == 'onion':
            env.gold.signup_domain_id = an_onion(env).id
        else:
            env.club.registration_offer_id = None
        save()

    def test_it_is_not_offered_and_choosing_it_is_refused(self, env, provider, broken):
        with request_on(env.app, domain_by_id(env.first.id)):
            assert [offer.id for offer in registration_tiers()] == [env.basic.id]
        register(env, tier=env.gold.id)
        assert joiner() is None and not provider.called

    def test_the_payments_page_warns(self, env, broken, look):
        body = admin_page(env)
        assert 'Gold cannot be chosen when joining from another domain.' in body and str(signup_fault(env.gold)) in body

    def test_a_domain_whose_own_tier_cannot_be_chosen_sells_none(self, env):
        env.basic.signup_domain_id = env.club.id
        save(env.club, registration_mode='Closed')
        with request_on(env.app, domain_by_id(env.first.id)):
            assert registration_tiers() == []

    def test_nothing_is_warned_of_while_it_works(self, env, look):
        assert 'cannot be chosen when joining' not in admin_page(env)
        assert signup_domain(env.basic) is None and signup_fault(env.basic) is None

    def test_an_onion_offers_only_what_stays_on_it(self, env):
        onion = domain_by_id(an_onion(env).id)
        assert account_domain(env.gold, onion) is None and account_domain(env.basic, onion) == onion


class TestResumingAPayment:
    @pytest.mark.parametrize('name, host', [(f'joiner@{CLUB}', FIRST), ('joiner', CLUB), (FORM['real_email'], FIRST)])
    def test_logging_in_on_any_domain_leads_back_to_it(self, env, provider, name, host):
        register(env, tier=env.gold.id)
        provider.reset_mock()
        assert pay_link(log_in(env, name, host)) == CHECKOUT
        assert provider.call_args.args[0].id == env.gold.id and provider.call_args.args[2].startswith(f'https://{CLUB}/')

    @pytest.mark.parametrize('host', [FIRST, CLUB])
    def test_a_tier_the_home_domain_does_not_sell_is_never_replaced(self, env, provider, host):
        """The domain logged in on sells another tier, which the account did not choose."""
        register(env, tier=env.gold.id)
        db.session.add(OfferDomain(offer_id=env.gold.id, site_domain_id=env.first.id))
        save()
        provider.reset_mock()
        response = log_in(env, f'joiner@{CLUB}', host)
        body = response.get_data(as_text=True)
        assert response.status_code == 503 and not provider.called
        assert 'nothing was charged' in body and f'joiner@{CLUB}' in body

    def test_from_an_onion_the_browser_comes_back_to_the_onion(self, env, provider):
        from app.payments.registration import _result_url
        register(env, tier=env.gold.id)
        with patch('app.payments.registration.is_onion_request', return_value=True), \
                env.app.test_request_context(base_url='http://abc.onion'):
            assert CLUB not in _result_url(joiner(), 'success')


class TestTheHomeDomainsRules:
    """Whether an address must be proved, or an admin accept the account, is what the account's own domain asks: a laxer
    domain it signs up or logs in on is no way round it."""

    @pytest.fixture
    def club_asks(self, env):
        save(env.first, email_verification=False)
        save(env.club, email_verification=True)

    def gift(self, env):
        db.session.add(PromoCode(code='gift-gold', kind='gift', offer_id=env.gold.id, periods=1))
        db.session.commit()
        with patch('app.auth.util.send_email_verification') as mail:
            response = register(env, question='gift-gold')
        return response, mail

    def test_an_account_joined_with_a_code_proves_its_address(self, env, club_asks):
        response, mail = self.gift(env)
        assert joiner().verified is False and mail.called and response.location.endswith('/auth/check_email')

    def test_logging_in_on_the_laxer_domain_does_not_skip_it(self, env, club_asks):
        self.gift(env)
        response = log_in(env, f'joiner@{CLUB}')
        assert response.location.endswith('/auth/check_email')
        with env.client.session_transaction(base_url=f'https://{FIRST}') as session:
            assert '_user_id' not in session

    def test_the_fee_paid_sends_the_check_whichever_domain_hears_of_it(self, env, club_asks, provider):
        register(env, tier=env.gold.id)
        paid = [Paid(reference='in_1', amount_minor=5000, currency='usd', user_id=joiner().id, offer_id=env.gold.id),
                SubscriptionStarted(reference='sub_1', user_id=joiner().id, offer_id=env.gold.id)]
        with patch('app.payments.core.send_verification_email') as mail, request_on(env.app, domain_by_id(env.first.id)):
            apply_event('stripe', 'evt_1', paid)
        assert mail.called and joiner().verified is False

    def test_a_home_domain_that_asks_nothing_admits_at_once(self, env):
        save(env.club, email_verification=False)
        _response, mail = self.gift(env)
        assert joiner().verified is True and not mail.called

    def test_changing_the_address_on_the_laxer_domain_still_checks_it(self, env, club_asks):
        user = make_user(env.baseline.instance_local, 'member', local=True)
        user.site_domain_id = env.club.id
        db.session.commit()
        client = env.app.test_client()
        with client.session_transaction(base_url=f'https://{FIRST}') as session:
            session['_user_id'], session['_fresh'] = str(user.id), True
        blank = {f'extra_{part}_{number}': '' for part in ('label', 'text') for number in range(1, 5)}
        with patch('app.auth.util.send_verification_email'), patch('app.auth.util.request_new_address') as asked:
            post(env, client, f'/u/member@{CLUB}/profile', FIRST,
                 {**blank, 'title': 'Member', 'email': 'new@example.com', 'password': '', 'about': '', 'matrixuserid': '',
                  'timezone': 'Europe/London', 'submit': 'Save'})
        assert asked.called
        db.session.expire_all()
        assert user.title == 'Member' and user.email == 'member@example.com'

    def test_an_application_is_asked_for_by_the_home_domain(self, env):
        save(env.club, registration_mode='RequireApplication', application_question='Why?')
        self.gift(env)
        assert UserRegistration.query.filter_by(user_id=joiner().id).count() == 1


class TestWaitingForAnAdmin:
    """An account whose application waits is let in by no provider's login, nor by a domain that asks for none."""

    @pytest.fixture
    def applicant(self, env):
        save(env.first, registration_mode='Open')
        save(env.club, registration_mode='RequireApplication', application_question='Why?')
        user = make_user(env.baseline.instance_local, 'applicant', local=True)
        user.site_domain_id = env.club.id
        db.session.add(UserRegistration(user_id=user.id, answer='because', status=0))
        db.session.commit()
        return user

    def test_a_providers_login_waits_too(self, env, applicant):
        with env.app.test_request_context(base_url=f'https://{FIRST}'), patch('app.auth.oauth_util.login_user') as login:
            assert finalize_user_login(applicant, 'token', '127.0.0.1', '').location == '/auth/please_wait'
            assert not login.called
            UserRegistration.query.filter_by(user_id=applicant.id).delete()
            assert finalize_user_login(applicant, 'token', '127.0.0.1', '').location != '/auth/please_wait'
            assert login.called

    @pytest.mark.parametrize('host, mode, accepted, reached', [
        (FIRST, 'RequireApplication', False, False), (CLUB, 'RequireApplication', False, False),
        (FIRST, 'Closed', False, False), (FIRST, 'Open', False, True), (FIRST, 'RequireApplication', True, True)])
    def test_a_view_for_accepted_accounts_asks_the_home_domain(self, env, applicant, host, mode, accepted, reached):
        save(env.club, registration_mode=mode)
        applicant.private_key = 'a key' if accepted else None
        view = approval_required(lambda: 'reached')
        with request_on(env.app, domain_by_id((env.first if host == FIRST else env.club).id)), \
                patch('app.utils.current_user', applicant):
            answer = view()
        assert (answer == 'reached') if reached else (answer.location == '/auth/please_wait')


def test_a_country_either_domain_declines_is_declined(env):
    with request_on(env.app, domain_by_id(env.first.id)):
        assert not is_country_blocked('XX', domain_by_id(env.club.id))
        save(env.club, auto_decline_countries='YY\nXX')
        assert is_country_blocked('XX', domain_by_id(env.club.id)) and not is_country_blocked('XX')


def an_admin(env) -> User:
    return env.baseline.user1


def admin_page(env, path='/admin/payments') -> str:
    return admin(env).get(path, base_url=f'https://{FIRST}').get_data(as_text=True)


def admin(env):
    g.admin_ids = [an_admin(env).id]
    client = env.app.test_client()
    with client.session_transaction(base_url=f'https://{FIRST}') as session:
        session['_user_id'], session['_fresh'] = str(an_admin(env).id), True
    return client


class TestTheAdminPages:
    """Each provider's offer page sets the sign-up domain, and refuses one whose accounts would never lapse."""

    @pytest.fixture(params=['stripe', 'btcpay', 'paypal'])
    def saved(self, env, request):
        """Save the gold tier as an offer of the provider."""
        env.gold.provider_kind = request.param
        set_setting('payment_currency', 'usd')
        db.session.commit()
        client = admin(env)
        price = {'amount_minor': 5000, 'currency': 'usd', 'interval': 'month'}

        def save_offer(recurring=True, **values):
            data = {'title': 'Gold', 'offer_group': 'tiers', 'active': 'y', 'save': 'Save'}
            data |= {'stripe': {'price_id': 'price_Gold' if recurring else 'price_once'},
                     'btcpay': {'amount': '50', 'currency': 'USD', 'interval': 'month' if recurring else ''},
                     'paypal': {'plan_id': 'P-1'} if recurring else {'amount': '50', 'currency': 'USD'}}[request.param]
            described = SimpleNamespace(describe_price=lambda _id: price | ({} if recurring else {'interval': None}))
            with patch('app.admin.payments_routes.adapter_for', return_value=described):
                response = post(env, client, f'/admin/payments/offers/{env.gold.id}/edit', FIRST, {**data, **values})
            db.session.expire_all()
            return response
        return save_offer

    def test_it_is_stored_and_cleared(self, env, saved):
        assert saved(signup_domain_id=0).status_code == 302 and env.gold.signup_domain_id is None
        assert saved(signup_domain_id=env.club.id).status_code == 302 and env.gold.signup_domain_id == env.club.id
        assert saved().status_code == 302 and env.gold.signup_domain_id == env.club.id   # left out: kept

    def test_an_offer_without_one_saves_with_the_field_left_out(self, env, saved):
        save(env.gold, signup_domain_id=None)
        assert saved().status_code == 302 and env.gold.signup_domain_id is None

    @pytest.mark.parametrize('fault, message', [('free', 'Members of the sign-up domain do not pay.'),
                                                ('group', 'is paid for with another group of offers.')])
    def test_a_domain_where_it_would_never_lapse_is_refused(self, env, saved, fault, message):
        save(env.club, **({'paid_membership': False} if fault == 'free' else {'registration_offer_id': env.basic.id}))
        response = saved(title='New name', signup_domain_id=env.club.id, offer_group='tiers' if fault == 'free' else 'others')
        assert response.status_code == 200 and message in response.get_data(as_text=True)
        db.session.rollback()
        assert env.gold.title == 'Gold'

    def test_one_it_is_not_sold_on_is_refused(self, env, saved):
        page = saved(signup_domain_id=env.club.id, domains=[env.first.id]).get_data(as_text=True)
        assert 'The sign-up domain must be one of the domains this is sold on.' in page
        assert saved(signup_domain_id=env.club.id, domains=[env.first.id, env.club.id]).status_code == 302

    def test_a_one_off_payment_cannot_have_one(self, env, saved):
        page = saved(recurring=False, signup_domain_id=env.club.id).get_data(as_text=True)
        assert 'Only a subscription can have a sign-up domain.' in page

    def test_a_domain_that_cannot_be_one_is_no_choice(self, env, saved):
        onion = an_onion(env)
        assert saved(signup_domain_id=onion.id).status_code == 200

    def test_the_form_shows_it(self, env, look):
        assert 'Accounts of new members belong to' in admin_page(env, f'/admin/payments/offers/{env.gold.id}/edit')

    def test_the_domain_cannot_be_deleted_while_a_tier_uses_it(self, env):
        """Its accounts would silently be made on the domain joined on."""
        post(env, admin(env), f'/admin/domains/{env.club.id}/delete', FIRST, {})
        db.session.expire_all()
        assert db.session.get(SiteDomain, env.club.id) is not None and env.gold.signup_domain_id == env.club.id


def test_the_migration_goes_up_and_down(app, db_session):
    path = next(Path(__file__).parent.parent.glob('migrations/versions/*_signup_domain.py'))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    connection = db.session.connection()

    def kept():
        found = inspect(connection)
        return 'signup_domain_id' in {column['name'] for column in found.get_columns('offer')}, \
            [key['options'] for key in found.get_foreign_keys('offer') if key['name'] == 'fk_offer_signup_domain']

    with Operations.context(MigrationContext.configure(connection)):
        assert kept() == (True, [{'ondelete': 'SET NULL'}])
        migration.downgrade()
        assert kept() == (False, [])
        migration.upgrade()
        assert kept() == (True, [{'ondelete': 'SET NULL'}])
    db.session.rollback()
