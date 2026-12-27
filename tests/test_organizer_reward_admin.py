"""Admin -> Payments -> Codes: the organizer reward's settings, and its warning about a price that invites abuse."""
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from flask import g

from app import db
from app.complimentary import KIND as COMPLIMENTARY
from app.models import Role, RolePermission, Site
from app.tables.payments import Offer
from app.organizer_reward import (CODE_QUOTA_SETTING, LIFETIME_CAP_SETTING, OFFERS_SETTING, THRESHOLD_SETTING,
                                  code_quota, lifetime_cap, reward_offers, threshold)
from app.roles import set_offer_roles
from app.utils import get_setting, set_setting
from tests.factories import make_admin
from tests.test_paid_membership_codes_admin import login, post, somebody

PATH = '/admin/payments/codes/organizer'


@pytest.fixture
def env(app, api_baseline):
    """Two active tiers, one no longer sold, a one-off and a complimentary offer."""
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    organizer = Offer(provider_kind='btcpay', kind='subscription', title='Organizer', offer_group='tiers',
                      amount_minor=1500, currency='usd', interval='month')
    yearly = Offer(provider_kind='btcpay', kind='subscription', title='Organizer yearly', offer_group='tiers',
                   amount_minor=13500, currency='usd', interval='year')
    retired = Offer(provider_kind='btcpay', kind='subscription', title='Retired', offer_group='tiers',
                    amount_minor=900, currency='usd', interval='month', active=False)
    tip = Offer(provider_kind='btcpay', kind='donation', title='Tip', offer_group='tips', amount_minor=300,
                currency='usd')
    comp = Offer(provider_kind=COMPLIMENTARY, kind='subscription', title='Complimentary', offer_group='tiers')
    db.session.add_all([organizer, yearly, retired, tip, comp])
    db.session.commit()
    return SimpleNamespace(app=app, client=app.test_client(), baseline=api_baseline, organizer=organizer,
                           yearly=yearly, retired=retired, tip=tip, comp=comp)


@pytest.fixture
def admin(env):
    """The signed-in manager of monetization that most tests act as."""
    user = somebody(env, 'treasurer', 'manage monetization')
    login(env.client, user)
    return user


def save(env, offers=(), threshold_value='10', quota='110', lifetime='110'):
    """Post the reward's form with these offers and numbers."""
    return post(env, PATH, offers=[str(offer.id) for offer in offers], threshold=threshold_value, code_quota=quota,
                lifetime_cap=lifetime, save_organizer='Save')


def section(env):
    """The reward's form on the Codes page."""
    page = BeautifulSoup(env.client.get('/admin/payments/codes').get_data(as_text=True), 'html.parser')
    return page.find('form', attrs={'action': PATH})


class TestTheSection:
    def test_it_shows_the_current_values(self, env, admin):
        set_setting(OFFERS_SETTING, [env.yearly.id])
        set_setting(THRESHOLD_SETTING, 7)
        set_setting(CODE_QUOTA_SETTING, 60)
        set_setting(LIFETIME_CAP_SETTING, 200)
        form = section(env)
        selected = [option['value'] for option in form.find('select', attrs={'name': 'offers'}).find_all('option')
                    if option.has_attr('selected')]
        assert selected == [str(env.yearly.id)]
        assert form.find('input', attrs={'name': 'threshold'})['value'] == '7'
        assert form.find('input', attrs={'name': 'code_quota'})['value'] == '60'
        assert form.find('input', attrs={'name': 'lifetime_cap'})['value'] == '200'

    def test_it_shows_the_defaults_when_nothing_is_set(self, env, admin):
        form = section(env)
        assert form.find('input', attrs={'name': 'threshold'})['value'] == '10'
        assert form.find('input', attrs={'name': 'code_quota'})['value'] == '110'
        assert form.find('input', attrs={'name': 'lifetime_cap'})['value'] == '110'

    def test_only_active_subscription_tiers_are_offered(self, env, admin):
        values = {option['value'] for option in section(env).find('select', attrs={'name': 'offers'}).find_all('option')}
        assert values == {str(env.organizer.id), str(env.yearly.id)}


class TestSaving:
    def test_it_stores_the_four_settings(self, env, admin):
        answer = save(env, offers=[env.organizer, env.yearly], threshold_value='12', quota='150', lifetime='0')
        assert answer.status_code == 302
        assert reward_offers() == [env.organizer.id, env.yearly.id]
        assert (threshold(), code_quota(), lifetime_cap()) == (12, 150, 0)

    def test_choosing_no_offers_turns_the_reward_off(self, env, admin):
        set_setting(OFFERS_SETTING, [env.organizer.id])
        save(env, offers=[])
        assert get_setting(OFFERS_SETTING) == []

    def test_a_gone_offer_is_dropped_on_save(self, env, admin):
        set_setting(OFFERS_SETTING, [env.organizer.id, 999999])
        save(env, offers=[env.organizer])
        assert get_setting(OFFERS_SETTING) == [env.organizer.id]

    def test_a_qualifying_tier_no_longer_sold_is_kept_on_save(self, env, admin):
        """A tier taken off sale still qualifies its members, so saving the rest must keep it."""
        set_setting(OFFERS_SETTING, [env.retired.id, env.organizer.id])
        form = section(env)
        option = form.find('select', attrs={'name': 'offers'}).find('option', attrs={'value': str(env.retired.id)})
        assert option.has_attr('selected') and 'no longer sold' in option.get_text()
        assert save(env, offers=[env.retired, env.organizer], quota='150', lifetime='150').status_code == 302
        assert reward_offers() == [env.retired.id, env.organizer.id] and code_quota() == 150

    def test_a_qualifying_tier_no_longer_sold_may_be_dropped(self, env, admin):
        set_setting(OFFERS_SETTING, [env.retired.id])
        assert save(env, offers=[env.organizer]).status_code == 302
        assert reward_offers() == [env.organizer.id]

    @pytest.mark.parametrize('offer', ['retired', 'tip', 'comp'])
    def test_an_offer_that_is_not_an_active_tier_is_refused(self, env, admin, offer):
        answer = save(env, offers=[getattr(env, offer)])
        assert answer.status_code == 200
        assert get_setting(OFFERS_SETTING, None) is None

    @pytest.mark.parametrize('field, values, message', [
        ('threshold', {'threshold_value': '0'}, 'Number must be between 1 and 1000000'),
        ('code_quota', {'quota': '0'}, 'Number must be between 1 and 1000000'),
        ('lifetime_cap', {'lifetime': '-1'}, 'Number must be between 0 and 1000000'),
        ('threshold', {'threshold_value': ''}, 'This field is required'),
    ])
    def test_out_of_range_numbers_are_refused(self, env, admin, field, values, message):
        answer = save(env, offers=[env.organizer], **values)
        assert answer.status_code == 200
        assert message in answer.get_data(as_text=True)
        assert get_setting(OFFERS_SETTING, None) is None

    def test_the_quota_must_be_above_the_sites_cap_per_code(self, env, admin):
        set_setting('referral_max_per_code', 10)
        answer = save(env, offers=[env.organizer], quota='10', lifetime='10')
        assert answer.status_code == 200
        assert 'more than the site' in answer.get_data(as_text=True)
        assert get_setting(CODE_QUOTA_SETTING, None) is None

    def test_any_quota_is_taken_when_the_site_has_no_cap_per_code(self, env, admin):
        set_setting('referral_max_per_code', 0)
        save(env, offers=[env.organizer], quota='5', lifetime='5')
        assert code_quota() == 5

    def test_the_lifetime_cap_may_not_be_below_the_quota(self, env, admin):
        answer = save(env, offers=[env.organizer], quota='110', lifetime='50')
        assert answer.status_code == 200
        assert 'at least the quota' in answer.get_data(as_text=True)
        assert get_setting(LIFETIME_CAP_SETTING, None) is None

    def test_it_is_monetizations(self, env):
        login(env.client, somebody(env, 'nobody'))
        assert save(env, offers=[env.organizer]).status_code in (302, 403)
        assert get_setting(OFFERS_SETTING, None) is None

    def test_it_needs_csrf(self, env, admin):
        answer = env.client.post(PATH, data={'offers': [str(env.organizer.id)], 'threshold': '10',
                                             'code_quota': '110', 'lifetime_cap': '110', 'save_organizer': 'Save'})
        assert answer.status_code in (200, 400)
        assert get_setting(OFFERS_SETTING, None) is None


class TestTiersGivingARole:
    """A manager may not make a tier that gives a role they could not attach qualify, nor stop one qualifying."""

    @pytest.fixture
    def locked(self, env):
        """The yearly tier, giving a role that only an admin may attach."""
        helper = Role(name='Helper')
        helper.permissions.append(RolePermission(permission='administer all users', all_domains=True))
        db.session.add(helper)
        db.session.commit()
        set_offer_roles(make_admin(somebody(env, 'boss')), env.yearly, [helper])
        return env.yearly

    def test_a_manager_may_not_make_it_qualify(self, env, admin, locked):
        answer = save(env, offers=[env.organizer, locked])
        assert answer.status_code == 200
        assert 'Only an admin can do this for Organizer yearly' in answer.get_data(as_text=True)
        assert get_setting(OFFERS_SETTING, None) is None

    def test_a_manager_may_not_stop_it_qualifying(self, env, admin, locked):
        set_setting(OFFERS_SETTING, [locked.id])
        answer = save(env, offers=[env.organizer])
        assert 'Only an admin can do this for Organizer yearly' in answer.get_data(as_text=True)
        assert get_setting(OFFERS_SETTING) == [locked.id]

    def test_one_an_admin_chose_does_not_stop_a_manager_changing_the_rest(self, env, admin, locked):
        set_setting(OFFERS_SETTING, [locked.id])
        assert save(env, offers=[locked, env.organizer], quota='150', lifetime='150').status_code == 302
        assert reward_offers() == [locked.id, env.organizer.id] and code_quota() == 150

    def test_an_admin_may(self, env, locked):
        login(env.client, make_admin(somebody(env, 'chief')))
        assert save(env, offers=[locked]).status_code == 302
        assert reward_offers() == [locked.id]


def warning_of(env):
    """The price warning's text, or None."""
    page = BeautifulSoup(env.client.get('/admin/payments/codes').get_data(as_text=True), 'html.parser')
    found = page.find(class_='organizer-price-warning')
    return ' '.join(found.get_text(' ').split()) if found else None


def an_offer(title, amount, interval='month', currency='usd', provider='stripe', **values):
    """A tier for sale, `amount` in minor units."""
    offer = Offer(provider_kind=provider, kind='subscription', title=title, offer_group='tiers', amount_minor=amount,
                  currency=currency, interval=interval, **values)
    db.session.add(offer)
    db.session.commit()
    return offer


class TestThePriceWarning:
    """A member could refer accounts they pay for themselves, so the referred members needed, at the cheapest price,
    should cost more than the free tier is worth. Prices are compared by the month, a year counting as twelve, and one
    currency at a time.
    """

    def chosen(self, env, offers, needed):
        set_setting(OFFERS_SETTING, [offer.id for offer in offers])
        set_setting(THRESHOLD_SETTING, needed)

    def test_it_warns_when_the_referrals_cost_no_more_than_the_tier(self, env, admin):
        self.chosen(env, [env.organizer], 1)   # 1 x 135/12 = 11.25 a month, the tier 15
        text = warning_of(env)
        assert 'Organizer' in text and '$15.00' in text and '$11.25' in text and 'Organizer yearly' in text

    def test_no_warning_when_they_cost_more(self, env, admin):
        self.chosen(env, [env.organizer], 2)   # 22.50 > 15
        assert warning_of(env) is None

    def test_equal_is_warned(self, env, admin):
        an_offer('Half', 750)
        self.chosen(env, [env.organizer], 2)   # 2 x 7.50 = 15
        assert 'Half' in warning_of(env)

    def test_a_year_counts_as_twelve_months(self, env, admin):
        an_offer('Cheap yearly', 6000, interval='year')   # 5 a month
        self.chosen(env, [env.organizer], 2)   # 10 <= 15
        assert 'Cheap yearly' in warning_of(env) and '$5.00' in warning_of(env)

    def test_a_yearly_tier_is_compared_a_month_at_a_time(self, env, admin):
        self.chosen(env, [env.yearly], 1)   # the tier is 11.25 a month, and the cheapest is itself
        assert 'Organizer yearly' in warning_of(env)

    def test_other_currencies_are_left_out(self, env, admin):
        an_offer('Euro', 100, currency='eur')
        self.chosen(env, [env.organizer], 2)
        assert warning_of(env) is None

    @pytest.mark.parametrize('values', [dict(active=False), dict(provider='gift'), dict(amount=None),
                                        dict(interval='week')])
    def test_offers_a_referral_could_not_be_paying_are_left_out(self, env, admin, values):
        settings = dict(title='Not counted', amount=100) | values
        an_offer(settings.pop('title'), settings.pop('amount'), **settings)
        self.chosen(env, [env.organizer], 2)
        assert warning_of(env) is None

    def test_a_qualifying_tier_without_a_monthly_price_is_passed_over(self, env, admin):
        weekly = an_offer('Weekly', 100, interval='week')
        self.chosen(env, [weekly, env.organizer], 2)
        assert warning_of(env) is None

    def test_no_warning_with_the_reward_off(self, env, admin):
        self.chosen(env, [], 1)
        assert warning_of(env) is None

    def test_saving_is_still_allowed_and_then_warned(self, env, admin):
        response = save(env, offers=[env.organizer], threshold_value='1')
        assert response.status_code == 302 and threshold() == 1
        assert 'Organizer' in warning_of(env)
