"""Organizer reward periods (spec 2026-12-17-organizer-referral-reward-design.md D4, OR3, OR6, OR7, OR9, OR12, OR13;
plan 2026-12-17-organizer-reward-p2.md)."""
import importlib.util
from datetime import timedelta
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect

from app import db
from app.models import utcnow
from app.payments.adapters import adapter_for
from app.payments.adapters.base import InvalidWebhook, ProviderError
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
