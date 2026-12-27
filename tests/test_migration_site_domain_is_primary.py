"""Migrations e4b8c2d6a1f3 and b2d6f8a4c1e7. The first renames site_domain.is_default to is_primary, and its one-row
index with it, the rows keeping their values both ways. The second adds site.default_domain_id and names an index of
domain_config for the default domain.
"""
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

from app import db
from app.models import SiteDomain
from tests.schema_history import PrimaryAndDefault, load_revision


def test_the_revision_chain():
    migration = load_revision('e4b8c2d6a1f3_site_domain_is_primary.py')
    assert (migration.revision, migration.down_revision) == ('e4b8c2d6a1f3', 'f3a7c1e9d5b2')


def _columns_and_indexes(connection):
    inspector = inspect(connection)
    return ({column['name'] for column in inspector.get_columns('site_domain')},
            {index['name'] for index in inspector.get_indexes('site_domain')})


def test_it_renames_the_column_and_its_index_and_back(app, db_session):
    db.session.add_all([SiteDomain(domain='primary.example', is_primary=True), SiteDomain(domain='sister.example')])
    db.session.commit()
    db.session.close()
    rename = PrimaryAndDefault()
    with db.engine.connect() as connection:
        transaction = connection.begin()
        try:
            columns, indexes = _columns_and_indexes(connection)
            assert 'is_primary' in columns and 'is_default' not in columns
            assert 'ix_site_domain_one_primary' in indexes
            with Operations.context(MigrationContext.configure(connection)):
                rename.downgrade()
                columns, indexes = _columns_and_indexes(connection)
                assert 'is_default' in columns and 'is_primary' not in columns
                assert 'ix_site_domain_one_default' in indexes and 'ix_site_domain_one_primary' not in indexes
                before = dict(connection.execute(text('SELECT domain, is_default FROM site_domain')).all())
                rename.upgrade()
            after = dict(connection.execute(text('SELECT domain, is_primary FROM site_domain')).all())
            columns, indexes = _columns_and_indexes(connection)
        finally:
            transaction.rollback()
    assert before == after == {'primary.example': True, 'sister.example': False}
    assert 'is_primary' in columns and 'ix_site_domain_one_primary' in indexes


def test_the_default_domain_revision_chain():
    migration = load_revision('b2d6f8a4c1e7_site_default_domain.py')
    assert (migration.revision, migration.down_revision) == ('b2d6f8a4c1e7', 'e4b8c2d6a1f3')


def _site_and_config(connection):
    inspector = inspect(connection)
    return ('default_domain_id' in {column['name'] for column in inspector.get_columns('site')},
            {index['name'] for index in inspector.get_indexes('domain_config')})


def test_it_adds_the_column_and_renames_the_index_and_back(app, db_session):
    migration = load_revision('b2d6f8a4c1e7_site_default_domain.py')
    db.session.close()
    with db.engine.connect() as connection:
        transaction = connection.begin()
        try:
            assert _site_and_config(connection)[0] and 'ix_domain_config_default' in _site_and_config(connection)[1]
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
                column, indexes = _site_and_config(connection)
                assert not column and 'ix_domain_config_first' in indexes and 'ix_domain_config_default' not in indexes
                migration.upgrade()
            column, indexes = _site_and_config(connection)
        finally:
            transaction.rollback()
    assert column and 'ix_domain_config_default' in indexes


def test_the_downgrade_refuses_while_another_domain_is_the_default(app, db_session):
    import pytest
    from app.models import Site
    migration = load_revision('b2d6f8a4c1e7_site_default_domain.py')
    db.session.add(Site(id=1))
    db.session.add(SiteDomain(domain='primary.example', is_primary=True))
    sister = SiteDomain(domain='sister.example')
    db.session.add(sister)
    db.session.commit()
    db.session.get(Site, 1).default_domain_id = sister.id
    db.session.commit()
    db.session.close()
    with db.engine.connect() as connection:
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                with pytest.raises(RuntimeError, match='make the primary domain the default again'):
                    migration.downgrade()
        finally:
            transaction.rollback()
    db.session.get(Site, 1).default_domain_id = None
    db.session.commit()
