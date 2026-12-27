"""`flask reset-pwd`: sets a local account's password, typed hidden and confirmed. Without --user it is user 1's."""
import pytest

from app import cli, db
from app.models import User
from tests.factories import make_instance, make_user


@pytest.fixture
def commands(app, db_session):
    cli.register(app)  # pyfedi.py registers the commands; the test app has none
    return app.test_cli_runner()


@pytest.fixture
def accounts(db_session):
    """User 1, another local account and a remote one."""
    local = make_instance('test.piefed.local', software='piefed')
    remote = make_instance('remote.example', software='lemmy')
    first = make_user(local, 'firstadmin', local=True)
    assert first.id == 1
    first.set_password('original-pass')
    second = make_user(local, 'Moderator', local=True)
    second.set_password('original-pass')
    far = make_user(remote, 'faraway', local=False)
    db.session.commit()
    return first, second, far


def _checks(user_id, password):
    """Whether `password` is now the stored password of `user_id`."""
    db.session.expire_all()
    return db.session.get(User, user_id).check_password(password)


def test_without_a_user_it_resets_user_one(commands, accounts):
    first, second, _ = accounts

    result = commands.invoke(args=['reset-pwd'], input='brand-new-pass\nbrand-new-pass\n')

    assert result.exit_code == 0, result.output
    assert 'New password for firstadmin' in result.output
    assert 'Password has been set for firstadmin.' in result.output
    assert _checks(first.id, 'brand-new-pass')
    assert _checks(second.id, 'original-pass')


def test_the_password_is_not_echoed(commands, accounts):
    result = commands.invoke(args=['reset-pwd'], input='brand-new-pass\nbrand-new-pass\n')

    assert 'brand-new-pass' not in result.output


def test_a_named_user_is_found_whatever_the_case(commands, accounts):
    first, second, _ = accounts

    result = commands.invoke(args=['reset-pwd', '--user', 'moderator'], input='brand-new-pass\nbrand-new-pass\n')

    assert result.exit_code == 0, result.output
    assert 'Password has been set for Moderator.' in result.output
    assert _checks(second.id, 'brand-new-pass')
    assert _checks(first.id, 'original-pass')


def test_a_too_short_password_changes_nothing(commands, accounts):
    first, _, _ = accounts

    result = commands.invoke(args=['reset-pwd'], input='short\nshort\n')

    assert result.exit_code == 1
    assert 'Nothing was changed.' in result.output
    assert _checks(first.id, 'original-pass')


def test_a_mismatched_confirmation_is_asked_again(commands, accounts):
    first, _, _ = accounts

    result = commands.invoke(args=['reset-pwd'], input='brand-new-pass\ntypo-new-pass\nbrand-new-pass\nbrand-new-pass\n')

    assert result.exit_code == 0, result.output
    assert 'do not match' in result.output.lower()
    assert _checks(first.id, 'brand-new-pass')


@pytest.mark.parametrize('name', ['nobody', 'faraway'])
def test_an_unknown_or_remote_user_is_refused(commands, accounts, name):
    result = commands.invoke(args=['reset-pwd', '--user', name], input='brand-new-pass\nbrand-new-pass\n')

    assert result.exit_code == 1
    assert f'No local account is called {name}.' in result.output


def test_a_deleted_local_user_is_refused(commands, accounts):
    _, second, _ = accounts
    second.deleted = True
    db.session.commit()

    result = commands.invoke(args=['reset-pwd', '--user', 'Moderator'], input='brand-new-pass\nbrand-new-pass\n')

    assert result.exit_code == 1
