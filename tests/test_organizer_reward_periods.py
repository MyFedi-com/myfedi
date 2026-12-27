"""Organizer reward periods (spec 2026-12-17-organizer-referral-reward-design.md D4, OR3, OR6, OR7, OR9, OR12, OR13;
plan 2026-12-17-organizer-reward-p2.md)."""
import importlib.util
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask_babel import force_locale
from sqlalchemy import inspect

from app import db
from app.constants import NOTIF_DEFAULT
from app.email import send_organizer_reward_email
from app.messaging.catalog import BY_KEY
from app.models import Instance, Notification, utcnow
from app.tables.admin_messages import EmailTemplate
from app.tables.payments import MemberSubscription, Offer, Payment, Referral
from app.organizer_reward import OFFERS_SETTING, THRESHOLD_SETTING, _held_end, paying_referrals_by
from app.payments.adapters import adapter_for
from app.payments.adapters.base import InvalidWebhook, ProviderError
from app.payments.adapters.paypal_adapter import PaypalAdapter
from app.payments.adapters.stripe_adapter import StripeAdapter
from app.payments.core import apply_event, end_expired_prepaid, end_subscriptions_of, remind_expiring_prepaid
from app.payments.holding import first_charge_after, held_until
from app.payments.retention import end_expired_subscriptions
from app.payments.events import Refunded, RenewalResumed
from app.payments.rewards import NOT_RENEWED, RESTOPPED, WITHDRAWN, decide_rewards, stop_again, tell, withdraw_rewards
from app.utils import get_recipient_language, set_setting
from tests.factories import make_user
from tests import test_donations_and_membership_pages as pages
from tests.test_donations_and_membership_pages import get, holding, login, post

env = pages.env   # the subscription page tests' world, as a fixture here

SETTINGS = '/user/settings/subscription'


def reward_row(env, **values):
    values.setdefault('current_period_end', utcnow() + timedelta(days=20))
    row = holding(env, env.tier, reference='reward:test', **values)
    row.provider_kind = 'reward'
    db.session.commit()
    return row


class TestTheRewardKind:
    def test_it_is_found_and_like_a_gift(self, env):
        reward = adapter_for('reward')
        assert reward is not None and reward.kind == 'reward'
        assert reward.prepaid and not reward.available() and not reward.on_onion()

    def test_cancelling_asks_nobody(self, env):
        reward = adapter_for('reward')
        assert reward.cancel('reward:x') is None
        assert reward.cancel_at_period_end('reward:x') <= utcnow()

    @pytest.mark.parametrize('call', [
        lambda reward, env: reward.checkout(env.tier, env.member, 'ok', 'no'),
        lambda reward, env: reward.billing_portal_url('cus', 'back'),
        lambda reward, env: reward.describe_price('price'),
        lambda reward, env: reward.check_credentials({}),
    ], ids=['checkout', 'portal', 'price', 'credentials'])
    def test_what_only_a_provider_does_is_refused(self, env, call):
        with pytest.raises(ProviderError):
            call(adapter_for('reward'), env)

    def test_it_has_no_webhook(self, env):
        with pytest.raises(InvalidWebhook):
            adapter_for('reward').parse_webhook(b'{}', {})
        assert env.client.post('/payments/webhook/reward', data=b'{}', base_url=env.base).status_code == 404


class TestAMemberCannotCancelIt:
    def test_the_panel_offers_no_cancel(self, env):
        row = reward_row(env)
        login(env)
        body = get(env, SETTINGS)
        assert 'Furcas' in body and f'/donations/subscriptions/{row.id}/cancel' not in body

    def test_the_panel_says_it_is_a_referral_reward(self, env):
        row = reward_row(env)
        login(env)
        body = ' '.join(get(env, SETTINGS).split())
        date = row.current_period_end.strftime('%Y-%m-%d')
        assert f'Free until {date}: a referral reward, while enough of the members you referred keep paying.' in body
        assert 'pay again before then' not in body

    def test_the_route_refuses(self, env):
        row = reward_row(env)
        login(env)
        assert post(env, f'/donations/subscriptions/{row.id}/cancel', next=SETTINGS).status_code == 404
        assert row.ends_at is None


def _migration():
    path = next(Path(__file__).parent.parent.glob('migrations/versions/*_member_subscription_reward_columns.py'))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_the_migration_adds_and_drops_the_columns(app, db_session):
    migration = _migration()
    columns = lambda: {column['name'] for column in inspect(db.session.connection()).get_columns('member_subscription')}  # noqa: E731
    try:
        with Operations.context(MigrationContext.configure(db.session.connection())):
            assert {'renewal_noticed_at', 'reward_stopped_at'} <= columns()
            migration.downgrade()
            assert not {'renewal_noticed_at', 'reward_stopped_at'} & columns()
            migration.upgrade()
            assert {'renewal_noticed_at', 'reward_stopped_at'} <= columns()
    finally:
        db.session.rollback()


# --------------------------------------------------------------------------
# Task 3: deciding reward periods (D4, OR6, OR7, OR9, OR12, OR13)
# --------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def nothing_swallowed(request, caplog):
    """decide_rewards logs and moves on when one member fails, as the daily run must; a test must not pass because of
    it. Only a test of such a failure may see one: one named for it, or in a class that fails on purpose."""
    yield
    if 'failing' not in request.node.name and not getattr(request.cls, 'FAILS_ON_PURPOSE', False):
        assert 'not decided' not in caplog.text and 'not told' not in caplog.text


@pytest.fixture
def world(env):
    """env, with the reward on for its tier and a yearly one, a card tier in the same group, a threshold of 2, and the
    member's two paying referred members."""
    env.yearly = Offer(provider_kind='btcpay', kind='subscription', title='Furcas yearly', offer_group='tiers',
                       amount_minor=6000, currency='usd', interval='year')
    env.card = Offer(provider_kind='stripe', kind='subscription', title='Furcas by card', offer_group='tiers',
                     provider_price_id='price_c', amount_minor=666, currency='usd', interval='month')
    env.basic = Offer(provider_kind='btcpay', kind='subscription', title='Basic', offer_group='tiers',
                      amount_minor=200, currency='usd', interval='month')
    db.session.add_all([env.yearly, env.card, env.basic])
    db.session.commit()
    set_setting(OFFERS_SETTING, [env.tier.id, env.yearly.id, env.card.id])
    set_setting(THRESHOLD_SETTING, 2)
    env.payers = [paying(env, f'payer{number}') for number in range(2)]
    return env


def paying(env, name):
    user = make_user(Instance.query.filter_by(id=env.member.instance_id).one(), name, local=True)
    db.session.add(Referral(referrer_id=env.member.id, referred_id=user.id, code='code-1'))
    db.session.add(MemberSubscription(user_id=user.id, offer_id=env.tier.id, provider_kind='btcpay',
                                      provider_reference=f'paying:{name}', status='active',
                                      current_period_end=utcnow() + timedelta(days=200)))
    db.session.commit()
    return user


def owns(env, offer, days, provider='btcpay', reference=None, **values):
    """The member holds `offer`, prepaid to `days` from now (None: renewing, see values)."""
    row = MemberSubscription(user_id=env.member.id, offer_id=offer.id, provider_kind=provider,
                             provider_reference=reference or f'{provider}:own:{offer.id}:{days}', status='active',
                             created_at=utcnow() - timedelta(days=3),
                             current_period_end=utcnow() + timedelta(days=days) if days is not None else None, **values)
    db.session.add(row)
    db.session.commit()
    return row


def rewards_of(env):
    return MemberSubscription.query.filter_by(user_id=env.member.id, provider_kind='reward') \
        .order_by(MemberSubscription.id).all()


def near(moment, other):
    return abs((moment - other).total_seconds()) < 5


class TestTheWindow:
    @pytest.mark.parametrize('days, granted', [(11, False), (10, True), (3, True), (0.0001, True)])
    def test_only_inside_ten_days(self, world, days, granted):
        owns(world, world.tier, days)
        decide_rewards()
        assert bool(rewards_of(world)) is granted

    def test_nothing_with_the_reward_off(self, world):
        set_setting(OFFERS_SETTING, [])
        owns(world, world.tier, 5)
        assert decide_rewards() == []
        assert rewards_of(world) == []


class TestGranting:
    def test_it_starts_when_what_is_held_runs_out_and_lasts_one_month(self, world):
        held = owns(world, world.tier, 5)
        told = decide_rewards()
        (reward,) = rewards_of(world)
        assert reward.offer_id == world.tier.id and reward.status == 'active'
        assert reward.provider_reference.startswith('reward:')
        assert near(reward.current_period_end, held.current_period_end + timedelta(days=30))
        assert held.current_period_end == db.session.get(MemberSubscription, held.id).current_period_end   # PM8
        assert told == [('granted', world.member.id, reward.id)]

    def test_a_yearly_tier_gets_a_year(self, world):
        """OR12."""
        held = owns(world, world.yearly, 5)
        decide_rewards()
        assert near(rewards_of(world)[0].current_period_end, held.current_period_end + timedelta(days=365))

    def test_a_gift_is_followed_by_a_period(self, world):
        """OR9."""
        gift = owns(world, world.tier, 4, provider='gift')
        decide_rewards()
        assert near(rewards_of(world)[0].current_period_end, gift.current_period_end + timedelta(days=30))

    def test_a_reward_period_is_followed_by_the_next(self, world):
        first = owns(world, world.tier, 6, provider='reward')
        decide_rewards()
        (_first, second) = rewards_of(world)
        assert near(second.current_period_end, first.current_period_end + timedelta(days=30))

    def test_a_second_run_does_nothing(self, world):
        owns(world, world.tier, 5)
        decide_rewards()
        assert decide_rewards() == []
        assert len(rewards_of(world)) == 1

    def test_monthly_to_yearly_takes_the_offer_held_then(self, world):
        """OR12: a member who moved to the yearly tier gets a year at the next period."""
        owns(world, world.tier, 2, provider='reward', reference='last-month')
        yearly = owns(world, world.yearly, 6)
        decide_rewards()
        newest = rewards_of(world)[-1]
        assert newest.offer_id == world.yearly.id
        assert near(newest.current_period_end, yearly.current_period_end + timedelta(days=365))

    def test_tier_roles_and_access_follow(self, world):
        owns(world, world.tier, 5)
        with patch('app.payments.rewards.sync_tier_roles') as roles, \
                patch('app.payments.rewards.refresh_access') as access:
            decide_rewards()
        roles.assert_called_once_with(world.member)
        access.assert_called_once_with(world.member)


def card(env, reference='sub_card', days=5, offer=None, provider='stripe', **values):
    """The member renews `offer` (the card tier) by itself, paid for and billing again in `days`. Alone in its group, as
    a subscription starting ends the others (M7)."""
    offer = offer or env.card
    row = owns(env, offer, None, provider=provider, reference=reference, renews_at=utcnow() + timedelta(days=days),
               **values)
    db.session.add(Payment(user_id=env.member.id, offer_id=offer.id, provider_kind=provider,
                           provider_reference=f'in:{reference}', amount_minor=666, currency='usd', status='paid',
                           created_at=utcnow() - timedelta(days=3)))
    db.session.commit()
    return row


class TestStoppingRenewals:
    def test_a_card_renewal_is_stopped_at_its_period_end_first(self, world):
        row = card(world)
        with patch.object(StripeAdapter, 'cancel_at_period_end', return_value=row.renews_at) as stop:
            decide_rewards()
        stop.assert_called_once_with('sub_card')
        assert row.ends_at == row.renews_at and row.status == 'active' and near(row.reward_stopped_at, utcnow())
        assert near(rewards_of(world)[0].current_period_end, row.renews_at + timedelta(days=30))

    def test_paypal_too(self, world):
        paypal_tier = Offer(provider_kind='paypal', kind='subscription', title='Furcas by PayPal', offer_group='tiers',
                            provider_price_id='P-1', amount_minor=666, currency='usd', interval='month')
        db.session.add(paypal_tier)
        db.session.commit()
        set_setting(OFFERS_SETTING, [world.tier.id, paypal_tier.id])
        row = card(world, 'I-PAYPAL', offer=paypal_tier, provider='paypal')
        with patch.object(PaypalAdapter, 'cancel_at_period_end', return_value=row.renews_at) as stop:
            decide_rewards()
        stop.assert_called_once_with('I-PAYPAL')
        assert row.ends_at == row.renews_at and row.reward_stopped_at is not None and len(rewards_of(world)) == 1

    def test_a_deferred_first_charge_earns_nothing_and_is_left_alone(self, world):
        """A card tier bought while a gift ran ends the gift (M7), and its first charge waits for the gift's end (PM8):
        it holds nothing paid for, so nothing follows it, and its charge goes ahead (security review 2026-12-17)."""
        trial = owns(world, world.card, None, provider='stripe', reference='sub_trial',
                     renews_at=utcnow() + timedelta(days=5))
        with patch.object(StripeAdapter, 'cancel_at_period_end') as stop:
            decide_rewards()
        stop.assert_not_called()
        assert trial.ends_at is None and rewards_of(world) == []

    def test_a_prepaid_one_is_not_stopped(self, world):
        owns(world, world.tier, 5)
        with patch.object(StripeAdapter, 'cancel_at_period_end') as stop:
            decide_rewards()
        stop.assert_not_called()
        assert len(rewards_of(world)) == 1

    def test_one_cancelled_already_is_not_stopped_and_followed_from_its_end(self, world):
        ends = utcnow() + timedelta(days=4)
        row = card(world, 'sub_done', ends_at=ends)
        with patch.object(StripeAdapter, 'cancel_at_period_end') as stop:
            decide_rewards()
        stop.assert_not_called()
        assert row.reward_stopped_at is None
        assert near(rewards_of(world)[0].current_period_end, ends + timedelta(days=30))   # capped at its end

    def test_a_provider_refusing_adds_nothing_and_the_next_run_tries_again(self, world, caplog):
        row = card(world, 'sub_refuses')
        with patch.object(StripeAdapter, 'cancel_at_period_end', side_effect=ProviderError('down')):
            assert decide_rewards() == []
        assert rewards_of(world) == [] and row.ends_at is None and row.reward_stopped_at is None
        assert 'organizer reward' in caplog.text
        with patch.object(StripeAdapter, 'cancel_at_period_end', return_value=row.renews_at):
            decide_rewards()
        assert len(rewards_of(world)) == 1 and row.ends_at == row.renews_at

    def test_another_run_granting_while_renewals_were_stopped_is_not_doubled(self, world):
        """Stopping a renewal commits, which lets the row lock go: a second run of the daily task may grant in between.
        The decision is taken again under a fresh lock before anything is added (security review 2026-12-17)."""
        row = card(world, 'sub_racing')

        def the_other_run_grants(reference):
            db.session.add(MemberSubscription(user_id=world.member.id, offer_id=world.card.id, provider_kind='reward',
                                              provider_reference='reward:other-run', status='active',
                                              current_period_end=row.renews_at + timedelta(days=30)))
            db.session.commit()
            return row.renews_at

        with patch.object(StripeAdapter, 'cancel_at_period_end', side_effect=the_other_run_grants):
            assert decide_rewards() == []
        assert [reward.provider_reference for reward in rewards_of(world)] == ['reward:other-run']

    def test_one_member_failing_leaves_the_others_done(self, world):
        other = make_user(Instance.query.filter_by(id=world.member.instance_id).one(), 'organizer2', local=True)
        for number in range(2):
            payer = make_user(Instance.query.filter_by(id=other.instance_id).one(), f'theirs{number}', local=True)
            db.session.add(Referral(referrer_id=other.id, referred_id=payer.id, code='code-2'))
            db.session.add(MemberSubscription(user_id=payer.id, offer_id=world.tier.id, provider_kind='btcpay',
                                              provider_reference=f'theirs:{number}', status='active',
                                              current_period_end=utcnow() + timedelta(days=100)))
        db.session.add(MemberSubscription(user_id=other.id, offer_id=world.tier.id, provider_kind='btcpay',
                                          provider_reference='other:own', status='active',
                                          current_period_end=utcnow() + timedelta(days=5)))
        db.session.commit()
        card(world, 'sub_broken')
        with patch.object(StripeAdapter, 'cancel_at_period_end', side_effect=RuntimeError('boom')):
            decide_rewards()
        assert rewards_of(world) == []
        assert MemberSubscription.query.filter_by(user_id=other.id, provider_kind='reward').count() == 1


class TestAStopNoRewardFollowed:
    """A renewal stopped for a period never added (it failed after the stop, then the count fell): told it is not free
    after its end, and reminded as any period that does not renew is (code review 2026-12-17)."""
    FAILS_ON_PURPOSE = True   # each test starts from a grant that failed after its stop

    def stopped(self, world):
        row = card(world, 'sub_stopped')
        with patch.object(StripeAdapter, 'cancel_at_period_end', return_value=row.renews_at), \
                patch('app.payments.rewards.refresh_access', side_effect=RuntimeError('boom')):
            decide_rewards()
        assert rewards_of(world) == [] and row.reward_stopped_at is not None and row.ends_at == row.renews_at
        return row

    def test_it_is_told_once_when_the_count_falls(self, world):
        row = self.stopped(world)
        world.payers[0].banned = True
        db.session.commit()
        with patch('app.payments.reward_notices.send_organizer_reward_email') as mail:
            assert decide_rewards() == [(NOT_RENEWED, world.member.id, row.id)]
            assert decide_rewards() == []
        mail.assert_called_once_with(world.member, 'not_renewed', 'Furcas by card', row.ends_at, 2)

    def test_while_the_count_holds_the_next_run_grants(self, world):
        row = self.stopped(world)
        with patch.object(StripeAdapter, 'cancel_at_period_end') as stop:
            decide_rewards()
        stop.assert_not_called()
        assert near(rewards_of(world)[0].current_period_end, row.ends_at + timedelta(days=30))

    def test_it_is_reminded_to_its_end(self, world):
        row = self.stopped(world)
        with patch('app.payments.core.send_prepaid_reminder') as remind:
            assert remind_expiring_prepaid() == 1
        remind.assert_called_once_with(world.member, 'Furcas by card', row.ends_at, 5)

    def test_not_once_a_reward_follows(self, world):
        self.stopped(world)
        decide_rewards()
        with patch('app.payments.core.send_prepaid_reminder') as remind:
            remind_expiring_prepaid()
        remind.assert_not_called()

    def test_one_the_reward_did_not_stop_is_not_reminded(self, world):
        card(world, 'sub_mine', ends_at=utcnow() + timedelta(days=5))   # cancelled, paid up to then (B7)
        set_setting(OFFERS_SETTING, [])
        with patch('app.payments.core.send_prepaid_reminder') as remind:
            assert remind_expiring_prepaid() == 0
        remind.assert_not_called()

    def test_failing_is_not_swallowed_silently(self, world, caplog):
        self.stopped(world)
        assert 'not decided: RuntimeError' in caplog.text


class TestNotQualifying:
    def below(self, world):
        world.payers[0].banned = True
        db.session.commit()

    def test_no_period_and_one_notice_for_a_reward_period(self, world):
        self.below(world)
        last = owns(world, world.tier, 5, provider='reward')
        assert decide_rewards() == [('not_renewed', world.member.id, last.id)]
        assert rewards_of(world) == [last]
        assert last.renewal_noticed_at is not None and last.reminded_at is not None
        assert decide_rewards() == []

    def test_no_notice_for_what_was_never_free(self, world):
        self.below(world)
        owns(world, world.tier, 5)
        assert decide_rewards() == [] and rewards_of(world) == []

    def test_back_up_before_the_end_is_granted_after_all(self, world):
        """OR6: the next period is paid for unless the count is back up by then."""
        self.below(world)
        last = owns(world, world.tier, 5, provider='reward')
        decide_rewards()
        paying(world, 'payer-late')
        told = decide_rewards()
        assert len(rewards_of(world)) == 2 and told == [('granted', world.member.id, rewards_of(world)[-1].id)]
        assert last.renewal_noticed_at is not None

    @pytest.mark.parametrize('case', ['banned', 'complimentary'])
    def test_never_for(self, world, case):
        owns(world, world.tier, 5)
        if case == 'banned':
            world.member.banned = True
            db.session.commit()
        else:
            comp = Offer(provider_kind='complimentary', kind='subscription', title='Complimentary', offer_group='tiers')
            db.session.add(comp)
            db.session.commit()
            owns(world, comp, None, provider='complimentary')
        decide_rewards()
        assert rewards_of(world) == []


class TestABannedMember:
    """Code review 2026-12-17: not told that too few referred members pay, which may not be so; reminded as anyone is."""

    def test_on_a_reward_period_is_told_nothing_and_reminded(self, world):
        last = owns(world, world.tier, 5, provider='reward')
        world.member.banned = True
        db.session.commit()
        assert decide_rewards() == []
        assert last.renewal_noticed_at is None and last.reminded_at is None and len(rewards_of(world)) == 1
        with patch('app.payments.core.send_prepaid_reminder') as remind:
            assert remind_expiring_prepaid() == 1
        remind.assert_called_once()


class TestTierChanges:
    def test_a_tier_that_does_not_qualify_gets_no_further_period(self, world):
        """OR7: what they hold of it is theirs; no reward follows it."""
        owns(world, world.tier, 2, provider='reward', reference='last')
        owns(world, world.basic, 8)
        decide_rewards()
        assert len(rewards_of(world)) == 1

    def test_buying_while_a_reward_is_held_defers_the_charge_to_its_end(self, world):
        reward = owns(world, world.tier, 20, provider='reward')
        assert near(first_charge_after(world.member, world.basic), reward.current_period_end)


class TestTheDailyRun:
    def test_it_decides_before_it_reminds_or_ends(self, world):
        order = []
        with patch('app.payments.retention.decide_rewards', side_effect=lambda: order.append('decide') or []), \
                patch('app.payments.retention.remind_expiring_prepaid', side_effect=lambda: order.append('remind')), \
                patch('app.payments.retention.end_expired_prepaid', side_effect=lambda: order.append('end') or 0):
            end_expired_subscriptions()
        assert order == ['decide', 'remind', 'end']

    def test_the_last_period_running_out_lapses_like_any_other(self, world):
        last = owns(world, world.tier, 5, provider='reward')
        last.current_period_end = utcnow() - timedelta(minutes=1)
        db.session.commit()
        end_expired_prepaid()
        assert db.session.get(MemberSubscription, last.id).status == 'ended'

    def test_a_deleted_organizers_periods_end_with_the_account(self, world):
        reward = owns(world, world.tier, 20, provider='reward')
        with patch('app.payments.core.cancel_at_provider'):
            end_subscriptions_of(world.member)
        assert db.session.get(MemberSubscription, reward.id).status == 'ended'

    def test_the_count_is_one_query_for_everyone(self, world):
        owns(world, world.tier, 5)
        with patch('app.payments.rewards.paying_referrals_by', wraps=paying_referrals_by) as counted, \
                patch('app.payments.rewards.paying_referrals') as one_by_one:
            decide_rewards()
        counted.assert_called_once()
        one_by_one.assert_not_called()


# --------------------------------------------------------------------------
# Task 5: the notification and email (OR10)
# --------------------------------------------------------------------------

class TestTellingTheMember:
    def notices(self, world):
        return Notification.query.filter_by(user_id=world.member.id).order_by(Notification.id).all()

    def test_a_granted_period_is_told_by_notification_and_email(self, world):
        owns(world, world.tier, 5)
        unread = world.member.unread_notifications or 0
        with patch('app.payments.reward_notices.send_organizer_reward_email') as mail:
            decide_rewards()
        reward = rewards_of(world)[0]
        (notice,) = self.notices(world)
        assert notice.subtype == 'organizer_reward_granted' and notice.notif_type == NOTIF_DEFAULT
        assert notice.author_id == world.member.id and notice.url == SETTINGS
        assert reward.current_period_end.strftime('%Y-%m-%d') in notice.title
        assert world.member.unread_notifications == unread + 1
        mail.assert_called_once_with(world.member, 'granted', 'Furcas', reward.current_period_end, 2)

    def test_a_period_not_renewed_is_told_once(self, world):
        world.payers[0].banned = True
        db.session.commit()
        last = owns(world, world.tier, 5, provider='reward')
        with patch('app.payments.reward_notices.send_organizer_reward_email') as mail:
            decide_rewards()
            decide_rewards()
        (notice,) = self.notices(world)
        assert notice.subtype == 'organizer_reward_ended'
        assert last.current_period_end.strftime('%Y-%m-%d') in notice.title
        mail.assert_called_once_with(world.member, 'not_renewed', 'Furcas', last.current_period_end, 2)

    def test_a_mail_failing_leaves_the_notification_and_the_period(self, world, caplog):
        owns(world, world.tier, 5)
        with patch('app.payments.reward_notices.send_organizer_reward_email', side_effect=OSError('down')):
            decide_rewards()
        assert len(rewards_of(world)) == 1 and len(self.notices(world)) == 1
        assert 'organizer reward: no mail' in caplog.text

    def test_nobody_to_mail_still_gets_the_notification(self, world):
        world.member.email = ''
        db.session.commit()
        owns(world, world.tier, 5)
        with patch('app.payments.reward_notices.send_organizer_reward_email') as mail:
            decide_rewards()
        mail.assert_not_called()
        assert len(self.notices(world)) == 1

    def test_it_is_worded_in_the_members_language(self, world):
        owns(world, world.tier, 5)
        with patch('app.payments.reward_notices.get_recipient_language', return_value='fr') as language, \
                patch('app.payments.reward_notices.force_locale', wraps=force_locale) as locale, \
                patch('app.payments.reward_notices.send_organizer_reward_email'):
            decide_rewards()
        language.assert_called_once_with(world.member.id)
        locale.assert_called_once_with('fr')

    def test_the_notification_shows_in_the_list(self, world):
        owns(world, world.tier, 5)
        with patch('app.payments.reward_notices.send_organizer_reward_email'):
            decide_rewards()
        login(world)
        body = get(world, '/notifications')
        assert 'free until' in body


def test_the_alpha_api_lists_notifications_without_tripping_on_it(world, monkeypatch):
    """The alpha API passes over types it does not map, as it does the delivery alerts: no error, no item."""
    monkeypatch.setitem(world.app.config, 'ENABLE_ALPHA_API', 'true')
    owns(world, world.tier, 5)
    with patch('app.payments.reward_notices.send_organizer_reward_email'):
        decide_rewards()
    for status in ('All', 'Unread'):
        answer = world.client.get('/api/alpha/user/notifications', base_url=world.base, query_string={'status': status},
                                  headers={'Authorization': f'Bearer {world.member.encode_jwt_token()}'})
        assert answer.status_code == 200 and answer.get_json()['items'] == []


class TestTheEmails:
    def test_granted(self, env):
        until = utcnow() + timedelta(days=30)
        with patch('app.email.send_email') as send:
            send_organizer_reward_email(env.member, 'granted', 'Furcas', until, 10)
        date = until.strftime('%Y-%m-%d')
        assert send.call_args.args[0] == f'Your membership is free until {date}'
        text, body = send.call_args.kwargs['text_body'], send.call_args.kwargs['html_body']
        assert 'Furcas' in text and date in text and '10 of the members you referred' in text
        assert 'Furcas' in body and date in body

    def test_not_renewed(self, env):
        until = utcnow() + timedelta(days=5)
        with patch('app.email.send_email') as send:
            send_organizer_reward_email(env.member, 'not_renewed', 'Furcas', until, 10)
        date = until.strftime('%Y-%m-%d')
        assert send.call_args.args[0] == f'Your membership is not free after {date}'
        text, body = send.call_args.kwargs['text_body'], send.call_args.kwargs['html_body']
        assert 'fewer than 10 of the members you referred' in text.lower() and '/donations' in text   # the plans page
        assert '/donations">Renew my subscription</a>' in body

    @pytest.mark.parametrize('event, key', [('granted', 'organizer_reward_granted'),
                                            ('not_renewed', 'organizer_reward_ended')])
    def test_the_admins_text_is_used(self, env, event, key):
        until = utcnow() + timedelta(days=5)
        db.session.add(EmailTemplate(key=key, subject='{plan} until {free_until}',
                                     body='Hi {name}: {threshold} at {site_name}. [Plans]({renew_url})'))
        db.session.commit()
        with patch('app.email.send_email') as send:
            send_organizer_reward_email(env.member, event, 'Furcas', until, 7)
        assert send.call_args.args[0] == f"Furcas until {until.strftime('%Y-%m-%d')}"
        assert f'Hi {env.member.display_name()}: 7 at' in send.call_args.kwargs['text_body']

    def test_both_are_in_the_catalogue_and_editable(self):
        for key in ('organizer_reward_granted', 'organizer_reward_ended'):
            entry = BY_KEY[key]
            assert entry.editable
            assert {placeholder.name for placeholder in entry.placeholders} == {
                'name', 'site_name', 'plan', 'free_until', 'threshold', 'renew_url'}


# --------------------------------------------------------------------------
# Code review 2026-12-17: telling failing, a renewal turned back on, the sweep, refunds
# --------------------------------------------------------------------------

class TestTellingFailing:
    def test_one_member_failing_to_be_told_leaves_the_next_told(self, world):
        other = make_user(Instance.query.filter_by(id=world.member.instance_id).one(), 'organizer2', local=True)
        for number in range(2):
            payer = make_user(Instance.query.filter_by(id=other.instance_id).one(), f'theirs{number}', local=True)
            db.session.add(Referral(referrer_id=other.id, referred_id=payer.id, code='code-2'))
            db.session.add(MemberSubscription(user_id=payer.id, offer_id=world.tier.id, provider_kind='btcpay',
                                              provider_reference=f'theirs:{number}', status='active',
                                              current_period_end=utcnow() + timedelta(days=100)))
        db.session.add(MemberSubscription(user_id=other.id, offer_id=world.tier.id, provider_kind='btcpay',
                                          provider_reference='other:own', status='active',
                                          current_period_end=utcnow() + timedelta(days=5)))
        db.session.commit()
        owns(world, world.tier, 5)
        first = world.member.id < other.id
        real = get_recipient_language
        failing = {world.member.id if first else other.id}

        def language(user_id):
            if user_id in failing:
                raise RuntimeError('boom')
            return real(user_id)

        with patch('app.payments.reward_notices.get_recipient_language', side_effect=language), \
                patch('app.payments.reward_notices.send_organizer_reward_email') as mail:
            told = decide_rewards()
        assert len(told) == 2 and mail.call_count == 1
        assert Notification.query.filter(Notification.user_id.in_(failing)).count() == 0

    def test_the_failing_telling_is_logged(self, world, caplog):
        owns(world, world.tier, 5)
        with patch('app.payments.reward_notices.get_recipient_language', side_effect=RuntimeError('boom')):
            decide_rewards()
        assert 'not told (granted): RuntimeError' in caplog.text
        caplog.clear()   # nothing_swallowed: seen, and meant

    def test_the_reward_step_failing_leaves_the_reminders_and_the_sweep(self, world, caplog):
        due = owns(world, world.basic, 5)
        gone = owns(world, world.basic, -1)
        with patch('app.payments.retention.decide_rewards', side_effect=RuntimeError('boom')), \
                patch('app.payments.core.send_prepaid_reminder') as remind:
            end_expired_subscriptions()
        assert remind.called and gone.status == 'ended' and due.status == 'active'
        assert "the day's decisions failed: RuntimeError" in caplog.text


class TestARenewalTurnedBackOn:
    """The member renews again, in Stripe's billing portal, a renewal the reward stopped (code review 2026-12-17)."""

    def stopped(self, world, reward=True):
        row = card(world, 'sub_back', reward_stopped_at=utcnow(), ends_at=utcnow() + timedelta(days=5))
        if reward:
            owns(world, world.card, 35, provider='reward', reference='reward:after')
        return row

    def test_with_a_reward_following_it_is_stopped_again(self, world):
        row = self.stopped(world)
        with patch('app.payments.core.stop_renewal_again') as again:
            assert apply_event('stripe', 'evt_back', [RenewalResumed('sub_back')])
        again.assert_called_once_with('stripe', 'sub_back')
        assert row.ends_at is not None and row.reward_stopped_at is not None

    def test_with_none_following_the_member_means_to_pay(self, world):
        row = self.stopped(world, reward=False)
        with patch('app.payments.core.stop_renewal_again') as again:
            apply_event('stripe', 'evt_back', [RenewalResumed('sub_back')])
        again.assert_not_called()
        assert row.ends_at is None and row.reward_stopped_at is None and row.status == 'active'

    @pytest.mark.parametrize('case', ['not stopped by the reward', 'unknown', 'ended'])
    def test_anything_else_is_left_as_it_is(self, world, case):
        ends = utcnow() + timedelta(days=5)
        row = card(world, 'sub_back', ends_at=ends)   # cancelled by a refund, say (B6): our end stands
        if case == 'ended':
            row.reward_stopped_at, row.status = utcnow(), 'ended'
            db.session.commit()
        with patch('app.payments.core.stop_renewal_again') as again:
            apply_event('stripe', 'evt_back', [RenewalResumed('sub_other' if case == 'unknown' else 'sub_back')])
        again.assert_not_called()
        assert row.ends_at == ends

    def test_stopping_again_tells_the_member_why(self, world):
        row = self.stopped(world)
        later = row.ends_at + timedelta(hours=1)
        with patch.object(StripeAdapter, 'cancel_at_period_end', return_value=later) as stop:
            stop_again('stripe', 'sub_back')
        stop.assert_called_once_with('sub_back')
        assert row.ends_at == later
        (notice,) = Notification.query.filter_by(user_id=world.member.id).all()
        assert notice.subtype == 'organizer_reward_restopped' and 'stopped again' in notice.title

    @pytest.mark.parametrize('case', ['no reward', 'not stopped by the reward', 'gone'])
    def test_stopping_again_only_while_a_reward_follows(self, world, case):
        row = self.stopped(world, reward=case != 'no reward')
        if case == 'not stopped by the reward':
            row.reward_stopped_at = None
        elif case == 'gone':
            row.status = 'ended'
        db.session.commit()
        with patch.object(StripeAdapter, 'cancel_at_period_end') as stop:
            stop_again('stripe', 'sub_back')
        stop.assert_not_called()
        assert Notification.query.filter_by(user_id=world.member.id).count() == 0

    def test_a_provider_refusing_is_the_tasks_to_retry(self, world):
        self.stopped(world)
        with patch.object(StripeAdapter, 'cancel_at_period_end', side_effect=ProviderError('down')), \
                pytest.raises(ProviderError):
            stop_again('stripe', 'sub_back')


class TestTheSweep:
    def test_a_renewal_the_reward_stopped_is_cancelled_at_its_provider_when_it_ends(self, world):
        row = card(world, 'sub_over', reward_stopped_at=utcnow() - timedelta(days=40), ends_at=utcnow() - timedelta(hours=1))
        with patch('app.payments.core.cancel_at_provider') as cancel:
            end_expired_prepaid()
        cancel.assert_called_once_with('stripe', 'sub_over')
        assert row.status == 'ended'

    @pytest.mark.parametrize('case', ['cancelled by the member', 'prepaid'])
    def test_nothing_else_is(self, world, case):
        if case == 'prepaid':
            owns(world, world.tier, -1)
        else:
            card(world, 'sub_mine', ends_at=utcnow() - timedelta(hours=1))
        with patch('app.payments.core.cancel_at_provider') as cancel:
            assert end_expired_prepaid() == 1
        cancel.assert_not_called()


class TestARefund:
    """A refund ending a period ends the reward periods following it, and the member is told (code review 2026-12-17)."""

    def paid(self, world, reference):
        row = card(world, reference)
        reward = owns(world, world.card, 35, provider='reward', reference=f'reward:{reference}')
        return row, reward

    def test_the_reward_following_it_ends(self, world):
        row, reward = self.paid(world, 'sub_refunded')
        with patch('app.payments.core.cancel_at_provider'):
            apply_event('stripe', 'evt_refund', [Refunded('in:sub_refunded')])
        assert reward.status == 'ended' and reward.ended_at is not None and row.status == 'ended'
        (notice,) = Notification.query.filter_by(user_id=world.member.id).all()
        assert notice.subtype == 'organizer_reward_withdrawn' and 'Furcas by card' in notice.title

    def test_even_when_the_period_was_already_set_to_end(self, world):
        """Set to stop at a period end (the reward's own stop), the provider is still told to cancel: the member could
        turn the renewal back on (refund policy 2026-12-18: a whole refund ends it at once)."""
        row, reward = self.paid(world, 'sub_soon')
        row.ends_at = utcnow() + timedelta(hours=2)
        db.session.commit()
        with patch('app.payments.core.cancel_at_provider') as cancel:
            apply_event('stripe', 'evt_refund', [Refunded('in:sub_soon')])
        cancel.assert_called_once_with('stripe', 'sub_soon')
        assert reward.status == 'ended' and row.status == 'ended'

    def test_one_in_another_group_stands(self, world):
        row = card(world, 'sub_mine')
        other = Offer(provider_kind='btcpay', kind='subscription', title='Elsewhere', offer_group='other',
                      amount_minor=100, currency='usd', interval='month')
        db.session.add(other)
        db.session.commit()
        stands = owns(world, other, 30, provider='reward', reference='reward:elsewhere')
        with patch('app.payments.core.cancel_at_provider'):
            apply_event('stripe', 'evt_refund', [Refunded('in:sub_mine')])
        assert stands.status == 'active' and row.status == 'ended'

    def test_a_row_with_no_offer_has_none(self, world):
        row = card(world, 'sub_legacy')
        row.offer_id = None
        db.session.commit()
        assert withdraw_rewards(row) == []


class TestHeldEnd:
    def test_it_counts_as_held_until_does(self, world):
        """Code review 2026-12-17: a paid renewing row cancelled to a later end holds to that end, as held_until says."""
        row = card(world, 'sub_later', days=3, ends_at=utcnow() + timedelta(days=6))
        assert _held_end(row) == held_until(world.member, 'tiers') == row.ends_at

    def test_no_dates_holds_nothing(self, world):
        row = card(world, 'sub_undated')
        row.renews_at = None
        db.session.commit()
        assert _held_end(row) is None


def test_the_other_notices_say_why(world):
    reward = owns(world, world.card, 35, provider='reward', reference='reward:said')
    with patch('app.payments.reward_notices.send_organizer_reward_email') as mail:
        tell(RESTOPPED, world.member.id, reward.id)
        tell(WITHDRAWN, world.member.id, reward.id)
    mail.assert_not_called()
    titles = [notice.title for notice in Notification.query.filter_by(user_id=world.member.id).order_by(Notification.id)]
    assert reward.current_period_end.strftime('%Y-%m-%d') in titles[0] and 'withdrawn' in titles[1]

