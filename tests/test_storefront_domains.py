"""The site_domain table and its lookup in app/storefront.py: which hosts are served, which is primary, the cached list,
the startup check against SERVER_NAME, and the migration that seeds the first row.
"""
import importlib.util
import logging
from contextlib import contextmanager
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from cachelib import SimpleCache

from app import cache, db
from app.models import Site, SiteDomain
from app.storefront import (check_primary_domain, clear_domain_cache, primary_domain, domain_for_host,
                            domain_rows, is_registered_host, normalise_host)
from tests.schema_history import DomainConfigMigrations


def add_domain(domain, **kw):
    row = SiteDomain(domain=domain, **kw)
    db.session.add(row)
    db.session.commit()
    clear_domain_cache()
    return row


def test_empty_table_synthesises_default(db_session):
    rows = domain_rows()
    assert len(rows) == 1
    assert rows[0].domain == 'test.piefed.local'
    assert rows[0].is_primary and rows[0].scheme == 'https' and rows[0].federates
    assert primary_domain() == rows[0]
    assert is_registered_host('TEST.piefed.local:443')


def test_second_default_rejected(db_session):
    add_domain('test.piefed.local', is_primary=True)
    db.session.add(SiteDomain(domain='abc.onion', scheme='http', is_primary=True))
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


def test_domain_for_host_normalises(db_session):
    add_domain('test.piefed.local', is_primary=True)
    add_domain('abc.onion', scheme='http')
    for host in ('ABC.onion:80', 'abc.onion.'):
        row = domain_for_host(host)
        assert row.domain == 'abc.onion' and row.is_onion is True
    assert domain_for_host('evil.example') is None
    assert not is_registered_host('evil.example')
    assert primary_domain().domain == 'test.piefed.local'
    assert normalise_host('EXAMPLE.org.:8080') == 'example.org'


def test_no_default_row_falls_back_to_server_name(app, db_session, caplog):
    add_domain('abc.onion', scheme='http')
    assert primary_domain().domain == 'test.piefed.local'
    with caplog.at_level(logging.ERROR, logger=app.logger.name):
        check_primary_domain()
    assert 'none is the primary' in caplog.text


def test_mixed_protocol_default_is_https(app, db_session, monkeypatch):
    url = app.config['SERVER_URL']
    monkeypatch.setitem(app.config, 'HTTP_PROTOCOL', 'mixed')
    assert domain_rows()[0].scheme == 'https'
    assert app.config['SERVER_URL'] == url


def test_http_protocol_default_keeps_http(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'HTTP_PROTOCOL', 'http')
    assert domain_rows()[0].scheme == 'http'


def test_cache_cleared_on_change(db_session):
    assert len(domain_rows()) == 1
    add_domain('test.piefed.local', is_primary=True)
    add_domain('abc.onion', scheme='http')
    assert {r.domain for r in domain_rows()} == {'test.piefed.local', 'abc.onion'}


def test_cache_is_stale_until_the_commit(app, db_session, monkeypatch):
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    clear_domain_cache()
    assert {r.domain for r in domain_rows()} == {'test.piefed.local'}
    row = SiteDomain(domain='abc.onion', scheme='http')
    db.session.add(row)
    db.session.flush()
    assert {r.domain for r in domain_rows()} == {'test.piefed.local'}
    db.session.commit()   # a commit that writes a domain row clears the domain list
    assert {r.domain for r in domain_rows()} == {'abc.onion'}


def test_onion_flag_follows_domain(db_session):
    row = add_domain('x.example')
    assert row.is_onion is False
    row.domain = 'y.onion'
    assert row.is_onion is True


def test_synthesised_onion_server_name(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'SERVER_NAME', 'abc.onion')
    assert domain_rows()[0].is_onion is True


def load_migration(name: str = '*_site_domain.py'):
    path = next(Path(__file__).parent.parent.glob(f'migrations/versions/{name}'))
    spec = importlib.util.spec_from_file_location('site_domain_migration', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextmanager
def the_schema_of_the_seed():
    """site_domain as it was when the seeding migration wrote into it. Puts the current schema back afterwards."""
    per_domain_instance = load_migration('c8f4d2a6b9e1_per_domain_instance.py')
    configs = DomainConfigMigrations()   # the seed wrote site_domain's registration column
    with Operations.context(MigrationContext.configure(db.session.connection())):
        configs.downgrade()
    # Put back the check the schema has now, not a copy: an outdated copy would break later tests on the same worker.
    check = db.session.execute(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                                    "WHERE conname = 'ck_site_domain_registration'")).scalar()
    with Operations.context(MigrationContext.configure(db.session.connection())) as ops:
        per_domain_instance.downgrade()
        Operations(ops.migration_context).drop_constraint('ck_site_domain_registration', 'site_domain', type_='check')
    db.session.commit()
    try:
        yield
    finally:
        db.session.rollback()
        db.session.execute(text('DELETE FROM site_domain'))
        db.session.execute(text(f'ALTER TABLE site_domain ADD CONSTRAINT ck_site_domain_registration {check}'))
        with Operations.context(MigrationContext.configure(db.session.connection())):
            per_domain_instance.upgrade()
            configs.upgrade()
        db.session.commit()


@pytest.fixture
def seed_schema(db_session):
    with the_schema_of_the_seed():
        yield


def seeded_rows():
    return db.session.execute(text('SELECT domain, scheme, federates, registration, is_default, is_onion '
                                   'FROM site_domain')).all()


@pytest.mark.parametrize('mode,registration', [('Open', 'anyone'), ('RequireApplication', 'anyone'), ('Closed', 'admin')])
def test_migration_seeds_from_env(db_session, seed_schema, mode, registration):
    # the schema the seed ran on, where the mode is still a column of site
    db.session.execute(text("INSERT INTO site (id, name, registration_mode) VALUES (1, 's', :mode)"), {'mode': mode})
    db.session.commit()
    load_migration().seed_default(db.session.connection(), {'SERVER_NAME': 'Test.Piefed.LOCAL', 'HTTP_PROTOCOL': 'mixed'})
    db.session.commit()
    rows = seeded_rows()
    assert len(rows) == 1
    assert tuple(rows[0]) == ('test.piefed.local', 'https', True, registration, True, False)


@pytest.mark.parametrize('server_name,domain', [('127.0.0.1:5000', '127.0.0.1'), ('[::1]:5000', '::1'),
                                                 ('Sister.Onion.', 'sister.onion'), (None, 'localhost')])
def test_migration_seeds_the_bare_host(db_session, seed_schema, server_name, domain):
    load_migration().seed_default(db.session.connection(), {'SERVER_NAME': server_name, 'HTTP_PROTOCOL': 'http'})
    db.session.commit()
    assert [row.domain for row in seeded_rows()] == [domain]


def test_startup_check_logs_mismatch(app, db_session, caplog):
    add_domain('other.example', is_primary=True)
    with caplog.at_level(logging.ERROR, logger=app.logger.name):
        check_primary_domain()
    assert 'does not match SERVER_NAME' in caplog.text


def test_startup_check_quiet_when_matching(app, db_session, caplog):
    with caplog.at_level(logging.ERROR, logger=app.logger.name):
        check_primary_domain()
    assert caplog.text == ''


def test_startup_check_survives_missing_table(app, db_session, caplog):
    db.session.execute(db.text('ALTER TABLE site_domain RENAME TO site_domain_gone'))
    db.session.commit()
    clear_domain_cache()
    try:
        with caplog.at_level(logging.ERROR, logger=app.logger.name):
            check_primary_domain()
        assert caplog.text == ''
    finally:
        db.session.execute(db.text('ALTER TABLE site_domain_gone RENAME TO site_domain'))
        db.session.commit()


@pytest.mark.parametrize('rows', [
    [{'domain': 'abc.onion', 'scheme': 'http'}],                                           # no row names SERVER_NAME
    [{'domain': 'other.example', 'is_primary': True}, {'domain': 'abc.onion', 'scheme': 'http'}],   # a stale seed
])
def test_server_name_is_served_when_no_row_names_it(app, db_session, site, rows):
    """The canonical site, its inbox included, must never answer 421 because the rows were seeded under another
    SERVER_NAME.
    """
    db.session.query(SiteDomain).delete()   # the migration's seed row survives until the first truncate
    for row in rows:
        add_domain(**row)
    served = domain_for_host('TEST.piefed.local:443')
    assert served is not None
    assert (served.domain, served.scheme, served.is_primary) == ('test.piefed.local', 'https', True)
    assert domain_for_host('abc.onion').domain == 'abc.onion'
    assert domain_for_host('evil.example') is None
    response = app.test_client().get('/robots.txt', base_url='https://test.piefed.local')
    assert response.status_code == 200


def test_the_seed_schema_is_put_back_as_it_was(db_session):
    """Later tests on this worker need the newest schema: no registration check left behind, and a domain's members able
    to pay."""
    def schema():
        """The registration checks, and the columns of each table there is."""
        checks = db.session.execute(text("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                                         "WHERE conname LIKE 'ck_%_registration'")).all()
        inspector = inspect(db.session.connection())
        return dict(checks), {table: {column['name'] for column in inspector.get_columns(table)}
                              for table in ('site_domain', 'domain_config') if inspector.has_table(table)}

    newest = schema()
    assert newest[0] == {} and 'paid_membership' in newest[1]['domain_config']
    with the_schema_of_the_seed():
        assert 'registration' in schema()[1]['site_domain']
    assert schema() == newest
