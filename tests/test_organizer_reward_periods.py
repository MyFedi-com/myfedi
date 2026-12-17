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
from app.models import EmailTemplate, Instance, MemberSubscription, Notification, Offer, Payment, Referral, utcnow
from app.organizer_reward import OFFERS_SETTING, THRESHOLD_SETTING, paying_referrals_by
from app.payments.adapters import adapter_for
from app.payments.adapters.base import InvalidWebhook, ProviderError
from app.payments.adapters.paypal_adapter import PaypalAdapter
from app.payments.adapters.stripe_adapter import StripeAdapter
from app.payments.core import end_expired_prepaid, end_subscriptions_of
from app.payments.holding import first_charge_after
from app.payments.retention import end_expired_subscriptions
from app.payments.rewards import decide_rewards
from app.utils import set_setting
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
    path = next(Path(__file__).parent.parent.glob('migrations/versions/*_member_subscription_renewal_noticed_at.py'))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_the_migration_adds_and_drops_the_column(app, db_session):
    migration = _migration()
    columns = lambda: {column['name'] for column in inspect(db.session.connection()).get_columns('member_subscription')}  # noqa: E731
    try:
        with Operations.context(MigrationContext.configure(db.session.connection())):
            assert 'renewal_noticed_at' in columns()
            migration.downgrade()
            assert 'renewal_noticed_at' not in columns()
            migration.upgrade()
            assert 'renewal_noticed_at' in columns()
    finally:
        db.session.rollback()


# --------------------------------------------------------------------------
# Task 3: deciding reward periods (D4, OR6, OR7, OR9, OR12, OR13)
# --------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def nothing_swallowed(request, caplog):
    """decide_rewards logs and moves on when one member fails, as the daily run must; a test must not pass because of
    it. Only the test of that failure may see one."""
    yield
    if 'failing' not in request.node.name:
        assert 'not decided' not in caplog.text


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


class TestStoppingRenewals:
    def test_a_card_renewal_is_stopped_at_its_period_end_first(self, world):
        renews = utcnow() + timedelta(days=7)
        card = owns(world, world.card, None, provider='stripe', reference='sub_card', renews_at=renews)
        db.session.add(Payment(user_id=world.member.id, offer_id=world.card.id, provider_kind='stripe',
                               provider_reference='in_card', amount_minor=666, currency='usd', status='paid',
                               created_at=utcnow() - timedelta(days=3)))
        db.session.commit()
        with patch.object(StripeAdapter, 'cancel_at_period_end', return_value=renews) as stop:
            decide_rewards()
        stop.assert_called_once_with('sub_card')
        assert card.ends_at == renews and card.status == 'active'
        assert near(rewards_of(world)[0].current_period_end, renews + timedelta(days=30))

    def test_paypal_too(self, world):
        paypal_tier = Offer(provider_kind='paypal', kind='subscription', title='Furcas by PayPal', offer_group='tiers',
                            provider_price_id='P-1', amount_minor=666, currency='usd', interval='month')
        db.session.add(paypal_tier)
        db.session.commit()
        set_setting(OFFERS_SETTING, [world.tier.id, paypal_tier.id])
        owns(world, world.tier, 5)
        bill = utcnow() + timedelta(days=5)
        row = owns(world, paypal_tier, None, provider='paypal', reference='I-PAYPAL')
        with patch.object(PaypalAdapter, 'cancel_at_period_end', return_value=bill) as stop:
            decide_rewards()
        stop.assert_called_once_with('I-PAYPAL')
        assert row.ends_at == bill

    def test_a_deferred_first_charge_is_stopped_too(self, world):
        """A card tier bought while something was held, its first charge not yet made: stopped, or it would charge for
        time the reward period covers."""
        owns(world, world.tier, 5)
        trial = owns(world, world.card, None, provider='stripe', reference='sub_trial')
        ends = utcnow() + timedelta(days=5)
        with patch.object(StripeAdapter, 'cancel_at_period_end', return_value=ends) as stop:
            decide_rewards()
        stop.assert_called_once_with('sub_trial')
        assert trial.ends_at == ends and len(rewards_of(world)) == 1

    def test_prepaid_and_cancelled_ones_are_left_alone(self, world):
        owns(world, world.tier, 5)
        owns(world, world.card, None, provider='stripe', reference='sub_done', ends_at=utcnow() + timedelta(days=4))
        with patch.object(StripeAdapter, 'cancel_at_period_end') as stop:
            decide_rewards()
        stop.assert_not_called()
        assert len(rewards_of(world)) == 1

    def test_a_provider_refusing_adds_nothing_and_the_next_run_tries_again(self, world, caplog):
        owns(world, world.tier, 5)
        card = owns(world, world.card, None, provider='stripe', reference='sub_refuses')
        with patch.object(StripeAdapter, 'cancel_at_period_end', side_effect=ProviderError('down')):
            assert decide_rewards() == []
        assert rewards_of(world) == [] and card.ends_at is None
        assert 'organizer reward' in caplog.text
        ends = utcnow() + timedelta(days=5)
        with patch.object(StripeAdapter, 'cancel_at_period_end', return_value=ends):
            decide_rewards()
        assert len(rewards_of(world)) == 1 and card.ends_at == ends

    def test_another_run_granting_while_renewals_were_stopped_is_not_doubled(self, world):
        """Stopping a renewal commits, which lets the row lock go: a second run of the daily task may grant in between.
        The decision is taken again under a fresh lock before anything is added (security review 2026-12-17)."""
        held = owns(world, world.tier, 5)
        owns(world, world.card, None, provider='stripe', reference='sub_racing')
        ends = utcnow() + timedelta(days=5)

        def the_other_run_grants(reference):
            db.session.add(MemberSubscription(user_id=world.member.id, offer_id=world.tier.id, provider_kind='reward',
                                              provider_reference='reward:other-run', status='active',
                                              current_period_end=held.current_period_end + timedelta(days=30)))
            db.session.commit()
            return ends

        with patch.object(StripeAdapter, 'cancel_at_period_end', side_effect=the_other_run_grants):
            assert decide_rewards() == []
        assert [row.provider_reference for row in rewards_of(world)] == ['reward:other-run']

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
        owns(world, world.tier, 5)
        owns(world, world.card, None, provider='stripe', reference='sub_broken')
        with patch.object(StripeAdapter, 'cancel_at_period_end', side_effect=RuntimeError('boom')):
            decide_rewards()
        assert rewards_of(world) == []
        assert MemberSubscription.query.filter_by(user_id=other.id, provider_kind='reward').count() == 1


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
        with patch('app.payments.rewards.send_organizer_reward_email') as mail:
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
        with patch('app.payments.rewards.send_organizer_reward_email') as mail:
            decide_rewards()
            decide_rewards()
        (notice,) = self.notices(world)
        assert notice.subtype == 'organizer_reward_ended'
        assert last.current_period_end.strftime('%Y-%m-%d') in notice.title
        mail.assert_called_once_with(world.member, 'not_renewed', 'Furcas', last.current_period_end, 2)

    def test_a_mail_failing_leaves_the_notification_and_the_period(self, world, caplog):
        owns(world, world.tier, 5)
        with patch('app.payments.rewards.send_organizer_reward_email', side_effect=OSError('down')):
            decide_rewards()
        assert len(rewards_of(world)) == 1 and len(self.notices(world)) == 1
        assert 'organizer reward: no mail' in caplog.text

    def test_nobody_to_mail_still_gets_the_notification(self, world):
        world.member.email = ''
        db.session.commit()
        owns(world, world.tier, 5)
        with patch('app.payments.rewards.send_organizer_reward_email') as mail:
            decide_rewards()
        mail.assert_not_called()
        assert len(self.notices(world)) == 1

    def test_it_is_worded_in_the_members_language(self, world):
        owns(world, world.tier, 5)
        with patch('app.payments.rewards.get_recipient_language', return_value='fr') as language, \
                patch('app.payments.rewards.force_locale', wraps=force_locale) as locale, \
                patch('app.payments.rewards.send_organizer_reward_email'):
            decide_rewards()
        language.assert_called_once_with(world.member.id)
        locale.assert_called_once_with('fr')

    def test_the_notification_shows_in_the_list(self, world):
        owns(world, world.tier, 5)
        with patch('app.payments.rewards.send_organizer_reward_email'):
            decide_rewards()
        login(world)
        body = get(world, '/notifications')
        assert 'free until' in body


def test_the_alpha_api_lists_notifications_without_tripping_on_it(world, monkeypatch):
    """The alpha API passes over types it does not map, as it does the delivery alerts: no error, no item."""
    monkeypatch.setitem(world.app.config, 'ENABLE_ALPHA_API', 'true')
    owns(world, world.tier, 5)
    with patch('app.payments.rewards.send_organizer_reward_email'):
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
        assert send.call_args.args[0] == f'Your membership is no longer free after {date}'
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
