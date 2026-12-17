"""Organizer referral reward (spec 2026-12-17-organizer-referral-reward-design.md OR1-OR12; plan P1)."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.models import MemberSubscription, Offer, Site, utcnow
from app.organizer_reward import (CODE_QUOTA_SETTING, LIFETIME_CAP_SETTING, OFFERS_SETTING, THRESHOLD_SETTING,
                                  code_quota, lifetime_cap, qualifies_for_quota, reward_offers, reward_on, threshold)
from app.utils import set_setting
from tests.factories import make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    db.session.get(Site, 1).private_instance = False
    organizer = Offer(provider_kind='btcpay', kind='subscription', title='Organizer', offer_group='tiers',
                      amount_minor=1500, currency='usd', interval='month')
    yearly = Offer(provider_kind='btcpay', kind='subscription', title='Organizer yearly', offer_group='tiers',
                   amount_minor=13500, currency='usd', interval='year')
    basic = Offer(provider_kind='btcpay', kind='subscription', title='Basic', offer_group='tiers',
                  amount_minor=200, currency='usd', interval='month')
    one_off = Offer(provider_kind='btcpay', kind='donation', title='Tip', offer_group='tips',
                    amount_minor=500, currency='usd')
    db.session.add_all([organizer, yearly, basic, one_off])
    member = make_user(api_baseline.instance_local, 'member', local=True)
    db.session.commit()
    return SimpleNamespace(app=app, organizer=organizer, yearly=yearly, basic=basic, one_off=one_off, member=member,
                           baseline=api_baseline)


def reward_for(*offers):
    set_setting(OFFERS_SETTING, [offer.id for offer in offers])


def holds(user, offer, provider='btcpay', status='active', ends_in_days=30, reference=None):
    row = MemberSubscription(user_id=user.id, offer_id=offer.id, provider_kind=provider,
                             provider_reference=reference or f'{provider}:{user.id}:{offer.id}:{status}',
                             status=status, current_period_end=utcnow() + timedelta(days=ends_in_days))
    db.session.add(row)
    db.session.commit()
    return row


class TestSettings:
    def test_defaults_when_unset(self, env):
        assert reward_offers() == []
        assert reward_on() is False
        assert threshold() == 10
        assert code_quota() == 110
        assert lifetime_cap() == 110

    def test_the_lifetime_cap_follows_the_code_quota_until_set(self, env):
        set_setting(CODE_QUOTA_SETTING, 50)
        assert lifetime_cap() == 50
        set_setting(LIFETIME_CAP_SETTING, 500)
        assert lifetime_cap() == 500

    def test_a_lifetime_cap_of_zero_is_unlimited(self, env):
        set_setting(LIFETIME_CAP_SETTING, 0)
        assert lifetime_cap() == 0

    def test_stored_values_are_read(self, env):
        set_setting(THRESHOLD_SETTING, 3)
        set_setting(CODE_QUOTA_SETTING, 40)
        assert (threshold(), code_quota()) == (3, 40)

    def test_only_existing_subscription_offers_are_kept(self, env):
        set_setting(OFFERS_SETTING, [env.organizer.id, env.one_off.id, 999999, 'nonsense', None])
        assert reward_offers() == [env.organizer.id]
        assert reward_on() is True

    def test_a_setting_that_is_not_a_list_means_none(self, env):
        set_setting(OFFERS_SETTING, 'everything')
        assert reward_offers() == []
        assert reward_on() is False

    @pytest.mark.parametrize('name,reader,default', [(THRESHOLD_SETTING, threshold, 10),
                                                      (CODE_QUOTA_SETTING, code_quota, 110)],
                             ids=['threshold', 'quota'])
    @pytest.mark.parametrize('stored', [None, 'ten', 0, -5], ids=['none', 'text', 'zero', 'negative'])
    def test_an_unusable_stored_number_falls_back_to_the_default(self, env, name, reader, default, stored):
        set_setting(name, stored)
        assert reader() == default

    @pytest.mark.parametrize('stored', [None, 'lots', -1], ids=['none', 'text', 'negative'])
    def test_an_unusable_lifetime_cap_follows_the_code_quota(self, env, stored):
        set_setting(LIFETIME_CAP_SETTING, stored)
        assert lifetime_cap() == 110


class TestQualifyingForTheQuota:
    @pytest.mark.parametrize('provider', ['btcpay', 'stripe', 'paypal', 'gift', 'complimentary'])
    def test_an_active_subscription_to_a_qualifying_offer_qualifies(self, env, provider):
        reward_for(env.organizer, env.yearly)
        holds(env.member, env.yearly, provider=provider)
        assert qualifies_for_quota(env.member) is True

    def test_an_ended_one_does_not(self, env):
        reward_for(env.organizer)
        holds(env.member, env.organizer, status='ended')
        assert qualifies_for_quota(env.member) is False

    def test_another_offer_does_not(self, env):
        reward_for(env.organizer)
        holds(env.member, env.basic)
        assert qualifies_for_quota(env.member) is False

    def test_nothing_held_does_not(self, env):
        reward_for(env.organizer)
        assert qualifies_for_quota(env.member) is False

    def test_nobody_qualifies_while_the_reward_is_off(self, env):
        holds(env.member, env.organizer)
        assert qualifies_for_quota(env.member) is False

    def test_no_member_does_not(self, env):
        reward_for(env.organizer)
        assert qualifies_for_quota(None) is False
