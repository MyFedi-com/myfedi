"""The organizer reward's rules in app/organizer_reward.py: its settings, who has the larger code quota, who counts as
a paying referred member, and which subscription a reward period follows.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from flask import g
from sqlalchemy import event

from app import db
from app.models import Site, utcnow
from app.tables.payments import MemberSubscription, Offer, Payment, Referral
from app.organizer_reward import (CODE_QUOTA_SETTING, LIFETIME_CAP_SETTING, OFFERS_SETTING, THRESHOLD_SETTING,
                                  code_quota, lifetime_cap, paying_referrals, paying_referrals_by, qualifies_for_quota,
                                  qualifies_for_reward, reward_offers, reward_on, rewarded_subscription, threshold)
from app.payments.holding import _paid_for
from app.utils import set_setting
from tests.factories import make_user


@pytest.fixture
def env(app, api_baseline):
    """A member, two organizer tiers (monthly and yearly), a cheaper tier and a one-off offer. The reward is off until
    `reward_for` names its offers.
    """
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
    """Turn the reward on for these offers."""
    set_setting(OFFERS_SETTING, [offer.id for offer in offers])


def holds(user, offer, provider='btcpay', status='active', ends_in_days=30, reference=None):
    """Give `user` a subscription to `offer` prepaid to `ends_in_days` from now."""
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


def referred(env, name, referrer=None, code='code-1'):
    """A member `referrer` (default env.member) referred, with a code of theirs."""
    user = make_user(env.baseline.instance_local, name, local=True)
    db.session.add(Referral(referrer_id=(referrer or env.member).id, referred_id=user.id, code=code))
    db.session.commit()
    return user


def renewing(user, offer, provider='stripe', paid=True, ends_in_days=None, reference=None, paid_before_minutes=0):
    """A subscription that renews by itself: it has no current_period_end, and counts as paid for when a settled
    payment exists.
    """
    row = MemberSubscription(user_id=user.id, offer_id=offer.id if offer else None, provider_kind=provider,
                             provider_reference=reference or f'{provider}:renewing:{user.id}', status='active',
                             current_period_end=None, created_at=utcnow(),
                             ends_at=utcnow() + timedelta(days=ends_in_days) if ends_in_days is not None else None)
    db.session.add(row)
    if paid:
        db.session.add(Payment(user_id=user.id, offer_id=offer.id if offer else None, provider_kind=provider,
                               provider_reference=f'pay:{row.provider_reference}', amount_minor=1500, currency='usd',
                               status='paid', created_at=utcnow() - timedelta(minutes=paid_before_minutes)))
    db.session.commit()
    return row


class TestPayingReferrals:
    def test_a_prepaid_paying_subscription_before_its_end_counts(self, env):
        holds(referred(env, 'a'), env.basic)
        assert paying_referrals(env.member) == 1

    def test_a_renewing_one_with_a_settled_payment_counts(self, env):
        renewing(referred(env, 'a'), env.basic)
        assert paying_referrals(env.member) == 1

    def test_a_payment_recorded_just_before_its_subscription_counts(self, env):
        renewing(referred(env, 'a'), env.basic, paid_before_minutes=30)
        assert paying_referrals(env.member) == 1

    def test_referrals_made_with_an_earlier_code_count(self, env):
        holds(referred(env, 'a', code='old-code'), env.basic)
        holds(referred(env, 'b', code='new-code'), env.basic)
        assert paying_referrals(env.member) == 2

    def test_any_tier_counts_not_only_qualifying_ones(self, env):
        reward_for(env.organizer)
        holds(referred(env, 'a'), env.basic)
        holds(referred(env, 'b'), env.organizer)
        assert paying_referrals(env.member) == 2

    @pytest.mark.parametrize('provider', ['btcpay', 'stripe', 'paypal'])
    def test_every_paying_provider_counts(self, env, provider):
        holds(referred(env, 'a'), env.basic, provider=provider)
        assert paying_referrals(env.member) == 1

    def test_a_migrated_subscription_counts_when_paid_for(self, env):
        renewing(referred(env, 'a'), None)
        assert paying_referrals(env.member) == 1

    @pytest.mark.parametrize('provider', ['gift', 'complimentary', 'reward'])
    def test_one_that_takes_no_money_does_not_count(self, env, provider):
        holds(referred(env, 'a'), env.basic, provider=provider)
        assert paying_referrals(env.member) == 0

    def test_a_refunded_prepaid_one_stops_counting_at_its_cancelled_end(self, env):
        """A refund leaves a prepaid row active with `ends_at` at its month's end. It counts until then, not until the
        end of the period it was paid for.
        """
        row = holds(referred(env, 'a'), env.basic, ends_in_days=300)
        row.ends_at = utcnow() - timedelta(minutes=1)
        db.session.commit()
        assert paying_referrals(env.member) == 0
        row.ends_at = utcnow() + timedelta(days=3)
        db.session.commit()
        assert paying_referrals(env.member) == 1

    def test_a_prepaid_one_past_its_end_does_not_count(self, env):
        holds(referred(env, 'a'), env.basic, ends_in_days=-1)
        assert paying_referrals(env.member) == 0

    def test_a_renewing_one_with_no_settled_payment_does_not_count(self, env):
        renewing(referred(env, 'a'), env.basic, paid=False)   # a deferred first charge
        assert paying_referrals(env.member) == 0

    def test_a_payment_from_before_the_subscription_began_does_not_count(self, env):
        renewing(referred(env, 'a'), env.basic, paid_before_minutes=24 * 60)
        assert paying_referrals(env.member) == 0

    def test_a_renewing_one_past_its_cancelled_end_does_not_count(self, env):
        renewing(referred(env, 'a'), env.basic, ends_in_days=-1)
        assert paying_referrals(env.member) == 0

    def test_a_renewing_one_cancelled_but_still_paid_up_counts(self, env):
        renewing(referred(env, 'a'), env.basic, ends_in_days=5)
        assert paying_referrals(env.member) == 1

    def test_an_ended_one_does_not_count(self, env):
        holds(referred(env, 'a'), env.basic, status='ended')
        assert paying_referrals(env.member) == 0

    @pytest.mark.parametrize('flag', ['banned', 'deleted'])
    def test_a_banned_or_deleted_referred_account_does_not_count(self, env, flag):
        user = referred(env, 'a')
        holds(user, env.basic)
        setattr(user, flag, True)
        db.session.commit()
        assert paying_referrals(env.member) == 0

    def test_another_members_referrals_do_not_count(self, env):
        other = make_user(env.baseline.instance_local, 'other', local=True)
        holds(referred(env, 'a', referrer=other), env.basic)
        assert paying_referrals(env.member) == 0

    def test_a_member_paying_twice_counts_once(self, env):
        user = referred(env, 'a')
        holds(user, env.basic, reference='first')
        holds(user, env.organizer, reference='second')
        assert paying_referrals(env.member) == 1

    def test_nobody_referred_is_zero(self, env):
        assert paying_referrals(env.member) == 0

    def test_no_member_is_zero(self, env):
        assert paying_referrals(None) == 0

    def test_the_rule_for_renewing_ones_is_the_one_holding_uses(self, env):
        """The SQL's answer for each renewing row must be `_paid_for`'s, for migrated rows (no offer) too."""
        cases = [('paid', {}), ('unpaid', {'paid': False}), ('early', {'paid_before_minutes': 24 * 60}),
                 ('migrated', {'offer': None}), ('migrated_unpaid', {'offer': None, 'paid': False})]
        for name, values in cases:
            referrer = make_user(env.baseline.instance_local, f'by_{name}', local=True)
            offer = values.pop('offer', env.basic)
            row = renewing(referred(env, name, referrer=referrer), offer, reference=f'r_{name}', **values)
            assert paying_referrals(referrer) == int(_paid_for(row)), name


class TestPayingReferralsForMany:
    def test_each_referrers_count_matches_the_single_count(self, env):
        other = make_user(env.baseline.instance_local, 'other', local=True)
        holds(referred(env, 'a'), env.basic)
        holds(referred(env, 'b'), env.basic)
        holds(referred(env, 'c', referrer=other), env.basic)
        nobody = make_user(env.baseline.instance_local, 'nobody', local=True)
        counts = paying_referrals_by([env.member.id, other.id, nobody.id])
        assert counts == {env.member.id: paying_referrals(env.member), other.id: paying_referrals(other),
                          nobody.id: 0} == {env.member.id: 2, other.id: 1, nobody.id: 0}

    def test_no_ids_is_empty_and_asks_nothing(self, env):
        seen = []
        def record(conn, cursor, statement, *_):
            seen.append(statement)
        event.listen(db.engine, 'before_cursor_execute', record)
        try:
            assert paying_referrals_by([]) == {}
        finally:
            event.remove(db.engine, 'before_cursor_execute', record)
        assert seen == []

    def test_it_is_one_query(self, env):
        ids = []
        for index in range(5):
            referrer = make_user(env.baseline.instance_local, f'referrer{index}', local=True)
            holds(referred(env, f'r{index}', referrer=referrer), env.basic)
            ids.append(referrer.id)
        db.session.commit()
        seen = []
        def record(conn, cursor, statement, *_):
            seen.append(statement)
        event.listen(db.engine, 'before_cursor_execute', record)
        try:
            counts = paying_referrals_by(ids)
        finally:
            event.remove(db.engine, 'before_cursor_execute', record)
        assert set(counts.values()) == {1}
        assert len(seen) == 1


def paying_referred(env, count, referrer=None):
    """Give `referrer` (default env.member) `count` paying referred members."""
    for number in range(count):
        holds(referred(env, f'payer{number}', referrer=referrer), env.basic)


class TestTheRewardedSubscription:
    @pytest.mark.parametrize('provider', ['btcpay', 'stripe', 'paypal', 'gift', 'reward'])
    def test_a_paid_gift_or_reward_row_of_a_qualifying_offer_is_it(self, env, provider):
        reward_for(env.organizer)
        row = holds(env.member, env.organizer, provider=provider)
        assert rewarded_subscription(env.member).id == row.id

    def test_a_complimentary_row_is_never_it(self, env):
        reward_for(env.organizer)
        holds(env.member, env.organizer, provider='complimentary')
        assert rewarded_subscription(env.member) is None

    def test_complimentary_in_the_group_means_none(self, env):
        reward_for(env.organizer, env.yearly)
        holds(env.member, env.organizer, provider='gift')
        holds(env.member, env.yearly, provider='complimentary')
        assert rewarded_subscription(env.member) is None

    def test_complimentary_in_another_group_does_not_matter(self, env):
        other = Offer(provider_kind='complimentary', kind='subscription', title='Complimentary', offer_group='other')
        db.session.add(other)
        db.session.commit()
        reward_for(env.organizer)
        row = holds(env.member, env.organizer)
        holds(env.member, other, provider='complimentary')
        assert rewarded_subscription(env.member).id == row.id

    @pytest.mark.parametrize('case', ['ended', 'not qualifying', 'reward off', 'nothing'])
    def test_otherwise_there_is_none(self, env, case):
        if case != 'reward off':
            reward_for(env.organizer)
        if case == 'ended':
            holds(env.member, env.organizer, status='ended')
        elif case == 'not qualifying':
            holds(env.member, env.basic)
        elif case == 'reward off':
            holds(env.member, env.organizer)
        assert rewarded_subscription(env.member) is None

    def test_the_one_held_longest_is_it(self, env):
        reward_for(env.organizer, env.yearly)
        holds(env.member, env.organizer, ends_in_days=10, reference='short')
        longer = holds(env.member, env.yearly, provider='gift', ends_in_days=200, reference='long')
        assert rewarded_subscription(env.member).id == longer.id

    def test_a_renewing_one_counts_to_its_paid_through_date(self, env):
        reward_for(env.organizer, env.yearly)
        holds(env.member, env.organizer, ends_in_days=10, reference='short')
        row = renewing(env.member, env.yearly)
        row.renews_at = utcnow() + timedelta(days=90)
        db.session.commit()
        assert rewarded_subscription(env.member).id == row.id

    def test_an_unpaid_renewing_one_holds_nothing_yet(self, env):
        """A deferred first charge counts for nothing until it is paid, as in held_until."""
        reward_for(env.organizer, env.yearly)
        held = holds(env.member, env.organizer, ends_in_days=10, reference='short')
        row = renewing(env.member, env.yearly, paid=False)
        row.renews_at = utcnow() + timedelta(days=90)
        db.session.commit()
        assert rewarded_subscription(env.member).id == held.id

    def test_one_that_holds_nothing_is_never_it(self, env):
        """Neither a deferred first charge never paid, nor a period past its end that the daily sweep has yet to end.
        """
        reward_for(env.organizer)
        row = renewing(env.member, env.organizer, paid=False)
        row.renews_at = utcnow() + timedelta(days=90)
        db.session.commit()
        assert rewarded_subscription(env.member) is None
        holds(env.member, env.organizer, ends_in_days=-1, reference='past')
        assert rewarded_subscription(env.member) is None

    def test_a_cancelled_end_caps_what_is_held(self, env):
        """A refund leaves a prepaid row active with `ends_at` at its month's end, and the sweep ends it then. What it
        holds runs out at `ends_at`, not at the end of the period it was paid for.
        """
        reward_for(env.organizer, env.yearly)
        refunded = holds(env.member, env.yearly, ends_in_days=300, reference='refunded')
        refunded.ends_at = utcnow() + timedelta(days=5)
        other = holds(env.member, env.organizer, ends_in_days=20, reference='other')
        db.session.commit()
        assert rewarded_subscription(env.member).id == other.id
        refunded.ends_at = utcnow() - timedelta(minutes=1)
        other.status = 'ended'
        db.session.commit()
        assert rewarded_subscription(env.member) is None

    def test_a_paid_renewing_one_with_no_date_yet_holds_nothing_known(self, env):
        """Webhooks arrive in any order, so its paid-through date may not be known yet. held_until counts nothing for
        it either.
        """
        reward_for(env.organizer)
        renewing(env.member, env.organizer)
        assert rewarded_subscription(env.member) is None

    def test_a_later_period_of_a_tier_that_does_not_qualify_means_none(self, env):
        """A member who moved to a tier that does not qualify gets no further reward period."""
        reward_for(env.organizer)
        holds(env.member, env.organizer, provider='reward', ends_in_days=3, reference='last')
        holds(env.member, env.basic, ends_in_days=40, reference='moved')
        assert rewarded_subscription(env.member) is None

    def test_an_earlier_one_of_another_tier_does_not_matter(self, env):
        reward_for(env.organizer)
        holds(env.member, env.basic, ends_in_days=3, reference='before')
        row = holds(env.member, env.organizer, ends_in_days=40, reference='now')
        assert rewarded_subscription(env.member).id == row.id

    def test_the_newest_on_a_tie(self, env):
        reward_for(env.organizer)
        older = holds(env.member, env.organizer, ends_in_days=30, reference='older')
        newer = holds(env.member, env.organizer, provider='reward', ends_in_days=30, reference='newer')
        newer.current_period_end = older.current_period_end
        db.session.commit()
        assert rewarded_subscription(env.member).id == newer.id


class TestQualifyingForTheReward:
    def test_at_the_threshold_and_not_below(self, env):
        reward_for(env.organizer)
        set_setting(THRESHOLD_SETTING, 3)
        holds(env.member, env.organizer)
        paying_referred(env, 2)
        assert qualifies_for_reward(env.member) is False
        holds(referred(env, 'third'), env.basic)
        assert qualifies_for_reward(env.member) is True

    def test_a_member_on_a_gift_qualifies(self, env):
        reward_for(env.organizer)
        set_setting(THRESHOLD_SETTING, 1)
        holds(env.member, env.organizer, provider='gift')
        paying_referred(env, 1)
        assert qualifies_for_reward(env.member) is True

    @pytest.mark.parametrize('case', ['banned', 'deleted', 'complimentary', 'not qualifying'])
    def test_never(self, env, case):
        reward_for(env.organizer)
        set_setting(THRESHOLD_SETTING, 1)
        paying_referred(env, 2)
        holds(env.member, env.basic if case == 'not qualifying' else env.organizer,
              provider='complimentary' if case == 'complimentary' else 'btcpay')
        if case in ('banned', 'deleted'):
            setattr(env.member, case, True)
            db.session.commit()
        assert qualifies_for_reward(env.member) is False
