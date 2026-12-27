"""`flask init-db`'s preconditions (app/cli.py). It refuses to start before `flask db upgrade` has run, on a database
that is not UTF8 and on a local SERVER_NAME. It carries on when the encoding cannot be read, and asks again for an
admin password under 8 characters.

The database is a stand-in, because init-db drops every table.
"""
from unittest.mock import MagicMock, patch

import pytest

from app import cli
from app.models import User
from tests.factories import make_site


@pytest.fixture
def init_db(app, db_session):
    """Runs init-db and returns (its output, the rows it added). `answers` and `passwords` are what the operator types,
    `extra` more arguments.
    """
    cli.register(app)

    def run(*, tables=('alembic_version',), encoding=('UTF8',), interactive='no', answers=(), passwords=(), extra=()):
        fake_db = MagicMock()
        fake_db.inspect.return_value.get_table_names.return_value = list(tables)
        if isinstance(encoding, Exception):
            fake_db.session.execute.side_effect = [encoding] + [MagicMock()] * 50
        else:
            fake_db.session.execute.return_value.fetchone.return_value = encoding
        typed, secret = iter(answers), iter(passwords)
        with patch('app.cli.db', fake_db), patch('builtins.input', lambda prompt='': next(typed)), \
                patch('app.cli.pwinput', lambda prompt='': next(secret)), \
                patch('app.cli.retrieve_block_list', return_value=''), \
                patch('app.cli.retrieve_peertube_block_list', return_value=''):
            result = app.test_cli_runner().invoke(args=['init-db', '--interactive', interactive, *extra])
        assert result.exception is None, result.exception
        return result.output, [call.args[0] for call in fake_db.session.add.call_args_list]
    return run


def test_without_the_migrations_table_it_stops_before_touching_anything(init_db):
    output, added = init_db(tables=('user',))

    assert "Error: alembic_version table not found. Please run 'flask db upgrade' first." in output
    assert added == []


@pytest.mark.parametrize('encoding', [('LATIN1',), ('SQL_ASCII',)])
def test_a_database_not_in_utf8_is_refused(init_db, encoding):
    output, added = init_db(encoding=encoding)

    assert f"Error: Database encoding is '{encoding[0]}' but must be UTF8" in output
    assert 'createdb -E UTF8 -T template0 pyfedi_new' in output
    assert added == []


@pytest.mark.parametrize('encoding', [('UTF8',), ('utf-8',), None])
def test_utf8_or_an_unknown_answer_carries_on(init_db, encoding):
    output, added = init_db(encoding=encoding)

    assert 'Initial setup is finished.' in output and added


def test_an_encoding_that_cannot_be_read_is_warned_about_and_setup_goes_on(init_db):
    output, added = init_db(encoding=RuntimeError('SHOW is not supported'))

    assert 'Warning: Could not check database encoding: SHOW is not supported' in output
    assert 'Initial setup is finished.' in output


def test_an_admin_password_under_eight_characters_is_asked_for_again(app, init_db):
    make_site()
    output, added = init_db(interactive='yes', answers=['siteadmin', 'admin@example.com'],
                            passwords=['short', '1234567', 'long enough'])

    assert output.count('Password must be at least 8 characters') == 2
    admin, = [row for row in added if isinstance(row, User)]
    assert admin.user_name == 'siteadmin' and admin.check_password('long enough')


@pytest.mark.parametrize('server_name', ['127.0.0.1:8030', '127.0.0.1', 'localhost:5000', 'localhost', 'app.localhost',
                                         '10.0.0.5', '[::1]:8030', '[2001:db8::1]', 'LOCALHOST'])
def test_a_loopback_or_bare_ip_server_name_is_refused_before_touching_anything(app, init_db, monkeypatch, server_name):
    """init-db writes SERVER_NAME into the first admin's ActivityPub URLs. An admin made on a test address keeps it
    after a rename, and every peer refuses what that admin sends.
    """
    monkeypatch.setitem(app.config, 'SERVER_NAME', server_name)

    output, added = init_db()

    assert f"Error: SERVER_NAME '{server_name}' is a local address" in output
    assert '--local-address' in output
    assert added == []


def test_a_local_address_is_set_up_when_asked_for(app, init_db, monkeypatch):
    monkeypatch.setitem(app.config, 'SERVER_NAME', '127.0.0.1:8030')

    output, added = init_db(extra=('--local-address',))

    assert 'Initial setup is finished.' in output and added


@pytest.mark.parametrize('server_name', ['piefed.example', 'piefed.example:8443', 'localhost.example', '127.example'])
def test_a_domain_name_is_set_up(app, init_db, monkeypatch, server_name):
    monkeypatch.setitem(app.config, 'SERVER_NAME', server_name)

    output, added = init_db()

    assert 'is a local address' not in output
    assert 'Initial setup is finished.' in output and added
