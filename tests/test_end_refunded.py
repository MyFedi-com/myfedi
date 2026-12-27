"""Admin, Users, Edit, Paid plans: an admin ends a paid plan whose payment they refunded in full where its provider does
not tell us, as with a bitcoin refund made outside its invoice.
"""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import current_app, g, session as flask_session
from flask_wtf.csrf import generate_csrf
from sqlalchemy import event

from app import db
from app.models import Notification, Site, utcnow
from app.tables.payments import MemberSubscription, Offer, Payment
from app.payments.refunds import paid_plans, settled_payment
from tests.factories import grant_permission, make_instance, make_user


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    """A site with a yearly plan by card and one in bitcoin, and a local member who holds neither."""
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    monkeypatch.setitem(current_app.config, 'STRIPE_SECRET_KEY', 'sk_test')
    card = Offer(provider_kind='stripe', kind='subscription', title='Furcas by card', offer_group='tiers',
                 provider_price_id='price_y', amount_minor=7500, currency='usd', interval='year')
    bitcoin = Offer(provider_kind='btcpay', kind='subscription', title='Furcas in bitcoin', offer_group='tiers',
                    amount_minor=7500, currency='usd', interval='year')
    db.session.add_all([card, bitcoin])
    member = make_user(api_baseline.instance_local, 'member', local=True)
    db.session.commit()
    return SimpleNamespace(app=app, client=app.test_client(), card=card, bitcoin=bitcoin, member=member,
                           baseline=api_baseline)


@pytest.fixture(autouse=True)
def provider():
    """The mocked call that cancels a plan at its provider."""
    with patch('app.payments.core.cancel_at_provider') as cancel:
        yield cancel


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'], session['_fresh'] = str(user.id), True


def post(env, path, **data):
    with env.app.test_request_context():
        g.pop('csrf_token', None)
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with env.client.session_transaction() as session:
        session['csrf_token'] = raw
    return env.client.post(path, data={'csrf_token': token, **data})


def flashes(env):
    with env.client.session_transaction() as session:
        return [message for _, message in session.get('_flashes', [])]


def plan(env, offer, reference='inv_1', kind=None, days_ago=30, **values):
    """An active plan of the member's; `kind` makes it a gift, a reward or a complimentary one."""
    row = MemberSubscription(user_id=env.member.id, offer_id=offer.id if offer else None,
                             provider_kind=kind or offer.provider_kind, provider_reference=reference, status='active',
                             created_at=utcnow() - timedelta(days=days_ago), **values)
    db.session.add(row)
    db.session.commit()
    return row


def paid(env, offer, reference, days_ago=30, status='paid'):
    """A payment of the member's for `offer`."""
    row = Payment(user_id=env.member.id, offer_id=offer.id, provider_kind=offer.provider_kind,
                  provider_reference=reference, amount_minor=7500, currency='usd', status=status,
                  created_at=utcnow() - timedelta(days=days_ago))
    db.session.add(row)
    db.session.commit()
    return row


@pytest.fixture
def treasurer(env):
    """Signs the client in as someone who may do both things the page needs."""
    user = make_user(env.baseline.instance_local, 'treasurer', local=True)
    db.session.commit()
    grant_permission(user, 'manage monetization')
    grant_permission(user, 'administer all users')
    login(env.client, user)
    return user


def end(env, row, confirm=True):
    return post(env, f'/admin/payments/subscriptions/{row.id}/end', **({'confirm': 'y'} if confirm else {}))


class TestTheEditPage:
    """The Paid plans part of the member's edit page."""
    def test_it_lists_each_paid_plan_with_a_guarded_end(self, env, treasurer):
        bitcoin = plan(env, env.bitcoin, current_period_end=utcnow() + timedelta(days=335))
        card = plan(env, env.card, reference='sub_1', renews_at=utcnow() + timedelta(days=335))
        body = env.client.get(f'/admin/user/{env.member.id}/edit').get_data(as_text=True)
        assert 'id="paid-plans"' in body and 'Furcas in bitcoin' in body and 'Furcas by card' in body
        for row in (bitcoin, card):
            assert f'/admin/payments/subscriptions/{row.id}/end' in body
            assert f'id="end-refunded-{row.id}"' in body and f'for="end-refunded-{row.id}"' in body
        assert bitcoin.current_period_end.strftime('%Y-%m-%d') in body

    def test_a_plan_whose_offer_is_gone_is_named_so(self, env, treasurer):
        plan(env, None, kind='btcpay')
        body = env.client.get(f'/admin/user/{env.member.id}/edit').get_data(as_text=True)
        assert 'A plan no longer offered' in body

    def test_gifts_rewards_and_ended_plans_are_not_listed(self, env, treasurer):
        plan(env, env.bitcoin, reference='gift:1', kind='gift')
        plan(env, env.bitcoin, reference='reward:1', kind='reward')
        ended = plan(env, env.bitcoin, reference='inv_old')
        ended.status = 'ended'
        db.session.commit()
        body = env.client.get(f'/admin/user/{env.member.id}/edit').get_data(as_text=True)
        assert 'id="paid-plans"' not in body

    def test_not_shown_to_one_without_manage_monetization(self, env):
        user = make_user(env.baseline.instance_local, 'moderator', local=True)
        db.session.commit()
        grant_permission(user, 'administer all users')
        login(env.client, user)
        plan(env, env.bitcoin)
        body = env.client.get(f'/admin/user/{env.member.id}/edit').get_data(as_text=True)
        assert 'id="paid-plans"' not in body


class TestEnding:
    """What ending a plan does to the plan, its payment, the provider and any reward that follows it."""
    def test_a_bitcoin_plan_ends_and_its_payment_is_refunded(self, env, treasurer, provider):
        row = plan(env, env.bitcoin, current_period_end=utcnow() + timedelta(days=335))
        payment = paid(env, env.bitcoin, 'inv_1')
        answer = end(env, row)
        assert answer.status_code == 302
        assert answer.headers['Location'].endswith(f'/admin/user/{env.member.id}/edit#paid-plans')
        assert row.status == 'ended' and row.ended_at is not None and row.ends_at is None
        assert payment.status == 'refunded'
        provider.assert_called_once_with('btcpay', 'inv_1')
        assert 'The plan has ended, and its payment is recorded as refunded.' in flashes(env)

    def test_a_renewing_plan_is_stopped_at_its_provider(self, env, treasurer, provider):
        row = plan(env, env.card, reference='sub_1', renews_at=utcnow() + timedelta(days=335))
        end(env, row)
        assert row.status == 'ended'
        provider.assert_called_once_with('stripe', 'sub_1')

    def test_with_no_settled_payment_it_still_ends(self, env, treasurer):
        row = plan(env, env.bitcoin)
        old = paid(env, env.bitcoin, 'inv_old', days_ago=400)
        end(env, row)
        assert row.status == 'ended' and old.status == 'paid'

    def test_reward_periods_following_it_end_and_the_member_is_told(self, env, treasurer):
        row = plan(env, env.card, reference='sub_1', renews_at=utcnow() + timedelta(days=10))
        reward = plan(env, env.card, reference='reward:1', kind='reward', days_ago=0,
                      current_period_end=utcnow() + timedelta(days=375))
        with patch('app.payments.reward_notices.send_organizer_reward_email'):
            end(env, row)
        assert reward.status == 'ended'
        [notice] = Notification.query.filter_by(user_id=env.member.id).all()
        assert notice.subtype == 'organizer_reward_withdrawn'

    def test_without_the_box_ticked_nothing_happens(self, env, treasurer, provider):
        row = plan(env, env.bitcoin)
        assert end(env, row, confirm=False).status_code == 302
        assert row.status == 'active' and not provider.called
        assert 'Tick the box to confirm its payment was refunded in full.' in flashes(env)

    def test_the_row_is_locked_so_a_second_request_finds_it_ended(self, env, treasurer):
        row = plan(env, env.bitcoin)
        statements = []

        def seen(conn, cursor, statement, *args):
            statements.append(statement)
        event.listen(db.engine, 'before_cursor_execute', seen)
        try:
            end(env, row)
        finally:
            event.remove(db.engine, 'before_cursor_execute', seen)
        assert any('FROM member_subscription' in s and 'FOR UPDATE OF member_subscription' in s for s in statements)
        assert end(env, row).status_code == 404


class TestRefused:
    """Plans, accounts and admins for which the request is refused."""
    @pytest.mark.parametrize('kind', ['gift', 'reward', 'complimentary'])
    def test_a_plan_nobody_paid_for(self, env, treasurer, kind):
        row = plan(env, env.bitcoin, reference=f'{kind}:1', kind=kind)
        assert end(env, row).status_code == 404 and row.status == 'active'

    def test_one_that_does_not_exist(self, env, treasurer):
        assert post(env, '/admin/payments/subscriptions/999999/end', confirm='y').status_code == 404

    def test_a_remote_or_deleted_account(self, env, treasurer):
        remote = make_user(make_instance('peer.example'), 'faraway')
        db.session.commit()
        row = plan(env, env.bitcoin)
        row.user_id = remote.id
        db.session.commit()
        assert end(env, row).status_code == 404
        row.user_id = env.member.id
        env.member.deleted = True
        db.session.commit()
        assert end(env, row).status_code == 404 and row.status == 'active'

    def test_one_without_manage_monetization(self, env):
        user = make_user(env.baseline.instance_local, 'moderator', local=True)
        db.session.commit()
        grant_permission(user, 'administer all users')
        login(env.client, user)
        row = plan(env, env.bitcoin)
        assert end(env, row).status_code in (302, 403, 404) and row.status == 'active'


class TestHelpers:
    """The two queries behind the page."""
    def test_settled_payment_is_the_newest_paid_one_since_it_began(self, env):
        row = plan(env, env.bitcoin, days_ago=30)
        paid(env, env.bitcoin, 'inv_old', days_ago=400)
        paid(env, env.bitcoin, 'inv_refunded', days_ago=1, status='refunded')
        first = paid(env, env.bitcoin, 'inv_1', days_ago=30)
        assert settled_payment(row) == first

    def test_paid_plans_newest_first_with_their_offers(self, env):
        older = plan(env, env.bitcoin, reference='inv_a', days_ago=60)
        newer = plan(env, env.card, reference='sub_b', days_ago=5)
        plan(env, env.bitcoin, reference='gift:x', kind='gift')
        assert paid_plans(env.member) == [(newer, env.card), (older, env.bitcoin)]
