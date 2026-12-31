"""The payments migrations: a site with Stripe in its environment keeps its plans and its subscribers."""
import importlib.util
from datetime import datetime
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

from app import db
from app.constants import DONOR_WHILE_SUBSCRIBED
from tests.schema_history import DomainConfigMigrations
from tests.factories import make_instance, make_user

TABLES = ('payment_provider', 'offer', 'offer_domain', 'payment', 'member_subscription', 'payment_event')


def load(name='payments'):
    path = next(Path(__file__).parent.parent.glob(f'migrations/versions/*_{name}.py'))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


@pytest.fixture
def conn(app, db_session, monkeypatch):
    """A connection with the payment tables taken away, as before the migration, and three local users: a subscriber,
    one with an empty subscription id and one who never subscribed. Later migrations whose tables or columns refer to
    the payment tables are undone first, newest first.
    """
    for name in ('STRIPE_MONTHLY_SMALL', 'STRIPE_MONTHLY_BIG', 'STRIPE_MONTHLY_SMALL_TEXT', 'STRIPE_MONTHLY_BIG_TEXT'):
        monkeypatch.delenv(name, raising=False)
    instance = make_instance('local.example')
    donor = make_user(instance, 'donor', local=True)
    donor.stripe_subscription_id = 'sub_one'
    donor.stripe_customer_id = 'cus_one'
    blank = make_user(instance, 'blank', local=True)
    blank.stripe_subscription_id = ''
    make_user(instance, 'never', local=True)
    db.session.commit()
    connection = db.session.connection()
    with Operations.context(MigrationContext.configure(connection)):
        DomainConfigMigrations().downgrade()
        load('tier_credits').downgrade()
        load('gift_periods').downgrade()   # it reads the offer table to turn periods back into days
        load('tier_roles').downgrade()
        load('btc_daily_price').downgrade()
        load('discount_codes').downgrade()
        load('promo_codes').downgrade()
        load('paid_membership').downgrade()
        load('prepaid_reminders').downgrade()
        load('paid_private_domains').downgrade()
        load().downgrade()
        yield connection
    db.session.rollback()


def upgrade():
    load().upgrade()


def test_the_downgrade_removes_it_all_and_keeps_the_stripe_columns(conn):
    inspector = inspect(conn)
    assert not any(inspector.has_table(table) for table in TABLES)
    columns = {column['name'] for column in inspector.get_columns('user')}
    assert 'donor_until' not in columns and {'stripe_customer_id', 'stripe_subscription_id'} <= columns


def test_it_makes_every_table(conn):
    upgrade()
    assert all(inspect(conn).has_table(table) for table in TABLES)


def test_a_site_with_no_stripe_gets_no_offers(conn):
    upgrade()
    assert conn.execute(text('SELECT count(*) FROM offer')).scalar() == 0


def test_a_sites_plans_become_legacy_offers_granting_the_label(conn, monkeypatch):
    monkeypatch.setenv('STRIPE_MONTHLY_SMALL', 'price_small')
    monkeypatch.setenv('STRIPE_MONTHLY_SMALL_TEXT', 'Pay 5')
    monkeypatch.setenv('STRIPE_MONTHLY_BIG', 'price_big')
    upgrade()
    rows = conn.execute(text('SELECT provider_kind, kind, title, offer_group, provider_price_id, amount_minor, '
                             'interval, grants_donor, position, active FROM offer ORDER BY position')).fetchall()
    assert [tuple(row) for row in rows] == [
        ('stripe', 'subscription', 'Pay 5', 'legacy', 'price_small', None, 'month', True, 0, True),
        ('stripe', 'subscription', 'price_big', 'legacy', 'price_big', None, 'month', True, 1, True)]


def test_subscribers_carry_over_with_the_label(conn):
    upgrade()
    rows = conn.execute(text('SELECT u.user_name, s.offer_id, s.provider_kind, s.provider_reference, s.status '
                             'FROM member_subscription s JOIN "user" u ON u.id = s.user_id')).fetchall()
    assert [tuple(row) for row in rows] == [('donor', None, 'stripe', 'sub_one', 'active')]
    until = dict(conn.execute(text('SELECT user_name, donor_until FROM "user" '
                                   "WHERE user_name IN ('donor', 'blank', 'never')")).fetchall())
    assert until == {'donor': DONOR_WHILE_SUBSCRIBED, 'blank': None, 'never': None}


def test_the_sentinel_is_the_apps(conn):
    assert datetime.fromisoformat(load().WHILE_SUBSCRIBED) == DONOR_WHILE_SUBSCRIBED


def load_links():
    path = next(Path(__file__).parent.parent.glob('migrations/versions/*_payment_link_offers.py'))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_the_url_column_comes_and_goes_and_takes_link_outs_with_it(app, db_session):
    connection = db.session.connection()
    connection.execute(text("INSERT INTO offer (provider_kind, kind, title, offer_group, url) "
                            "VALUES ('link', 'link', 'A', 'links', 'https://a.example/'), "
                            "('stripe', 'donation', 'B', 'plans', NULL)"))
    try:
        with Operations.context(MigrationContext.configure(connection)):
            load_links().downgrade()
            assert 'url' not in {column['name'] for column in inspect(connection).get_columns('offer')}
            assert [row[0] for row in connection.execute(text('SELECT title FROM offer'))] == ['B']
            load_links().upgrade()
            assert 'url' in {column['name'] for column in inspect(connection).get_columns('offer')}
    finally:
        db.session.rollback()


def test_tier_credits_makes_the_table_its_model_describes(app, db_session):
    """Columns, which may be empty, and indexes, as the model has them; and going back takes it away."""
    connection, migration = db.session.connection(), load('tier_credits')

    def described():
        found = inspect(connection)
        return {(column['name'], str(column['type']), column['nullable']) for column in found.get_columns('tier_credit')}, \
            {tuple(index['column_names']) for index in found.get_indexes('tier_credit')}, \
            {(key['constrained_columns'][0], key['referred_table'], key['options'].get('ondelete'))
             for key in found.get_foreign_keys('tier_credit')}
    model = described()
    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()
        assert not inspect(connection).has_table('tier_credit')
        migration.upgrade()
        assert described() == model
    db.session.rollback()


def test_the_link_to_a_replacement_comes_and_goes_as_its_model_describes(app, db_session):
    connection, migration = db.session.connection(), load('replaced_subscriptions')

    def described():
        found = inspect(connection)
        return [(str(column['type']), column['nullable']) for column in found.get_columns('member_subscription')
                if column['name'] == 'replaced_by_id'], \
            [index['name'] for index in found.get_indexes('member_subscription')
             if index['column_names'] == ['replaced_by_id']], \
            [(key['referred_table'], key['options'].get('ondelete'))
             for key in found.get_foreign_keys('member_subscription') if key['constrained_columns'] == ['replaced_by_id']]
    model = described()
    assert model == ([('INTEGER', True)], ['ix_member_subscription_replaced_by_id'], [('member_subscription', 'SET NULL')])
    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()
        assert described() == ([], [], [])
        migration.upgrade()
        assert described() == model
    db.session.rollback()
