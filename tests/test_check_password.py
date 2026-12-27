"""User.check_password: every stored hash, however malformed, gives True or False and never an exception, which would
make the login route answer 500 instead of "wrong password". Truncated columns, hand-edited rows and partial migrations
from another system all leave such hashes.

A legacy bcrypt hash still logs its owner in and is re-saved with werkzeug's method.
"""

from datetime import datetime

import pytest
from werkzeug.security import check_password_hash, generate_password_hash

from app import app_bcrypt, db
from app.models import User
from tests.factories import make_instance, make_user

# In the past, so that a fresh stamp shows: make_user leaves the column at the current time.
SAFE_PASSWORD_UPDATED_AT = datetime(2000, 1, 1)

# Each makes werkzeug raise ValueError, which leads to the bcrypt fallback, and then makes bcrypt raise too.
ESCAPING_HASHES = {
    # the payload is not bcrypt's base64 alphabet, so bcrypt rejects the salt
    'bcrypt_shaped_with_invalid_payload': '$2b$12$' + ('!' * 53),
    'truncated_bcrypt': '$2b$12$short',
    'unknown_method_prefix': '$argon9$x$y',
    # The others fail when werkzeug looks up the method. This one names a real method that rejects its parameters (n=0)
    # from inside.
    'valid_werkzeug_method_bad_parameters': 'scrypt:0:0:0$s$' + ('a' * 64),
}


@pytest.fixture
def user(app, db_session):
    """A local account whose password was last changed long ago."""
    make_instance('test.piefed.local', software='piefed')
    u = make_user(None, 'checkpassword', local=True)
    u.password_updated_at = SAFE_PASSWORD_UPDATED_AT
    db.session.commit()
    return u


class TestAMalformedHashDoesNotEscape:
    """Hashes that neither werkzeug nor bcrypt can read."""

    @pytest.mark.parametrize('shape', sorted(ESCAPING_HASHES))
    def test_a_malformed_hash_returns_false_rather_than_raising(self, user, shape):
        user.password_hash = ESCAPING_HASHES[shape]

        assert user.check_password('any-password-at-all') is False

    @pytest.mark.parametrize('shape', sorted(ESCAPING_HASHES))
    def test_the_malformed_hash_is_left_alone(self, user, shape):
        """Otherwise anyone could overwrite a stored hash by attempting a login."""
        original = ESCAPING_HASHES[shape]
        user.password_hash = original

        user.check_password('any-password-at-all')

        assert user.password_hash == original

    @pytest.mark.parametrize('shape', sorted(ESCAPING_HASHES))
    def test_these_hashes_really_do_take_the_bcrypt_fallback(self, user, shape):
        """Guards the two tests above: if a new werkzeug returned False for these instead of raising, they would pass
        without reaching the fallback.
        """
        hash_value = ESCAPING_HASHES[shape]

        with pytest.raises(ValueError):
            check_password_hash(hash_value, 'any-password-at-all')

        # as broad as the app's own guard: that bcrypt raises matters, not which class
        with pytest.raises(Exception):
            app_bcrypt.check_password_hash(hash_value, 'any-password-at-all')


class TestTheBehaviourThatMustNotChange:

    """Ordinary passwords, and accounts with none."""
    def test_a_correct_password_against_a_werkzeug_hash_returns_true(self, user):
        user.set_password('the-right-password')

        assert user.check_password('the-right-password') is True

    def test_a_wrong_password_returns_false(self, user):
        user.set_password('the-right-password')

        assert user.check_password('the-wrong-password') is False

    def test_edge_whitespace_is_stripped_when_a_password_is_set_and_checked(self, user):
        """Both methods strip (the owner's ruling), so the same password works wherever it was set."""
        user.set_password('  the-right-password  ')

        assert user.check_password('the-right-password') is True
        assert user.check_password('  the-right-password\t') is True

    def test_a_hash_of_an_unstripped_password_no_longer_matches(self, user):
        """The cost the ruling accepts: a password stored with edge whitespace before then needs a reset."""
        user.password_hash = generate_password_hash(' the-old-password ')

        assert user.check_password(' the-old-password ') is False

    def test_an_absent_hash_returns_false(self, user):
        """Every remote user, for one."""
        user.password_hash = None

        assert user.check_password('any-password-at-all') is False

    def test_an_empty_hash_returns_false(self, user):
        user.password_hash = ''

        assert user.check_password('any-password-at-all') is False


class TestAValidLegacyBcryptHashStillMigrates:
    """The fallback carries accounts forward from PieFed's bcrypt days."""

    def test_it_returns_true_and_rewrites_the_hash(self, user):
        user.password_hash = app_bcrypt.generate_password_hash('the-old-password').decode()
        db.session.commit()

        assert user.check_password('the-old-password') is True

        assert not user.password_hash.startswith('$2b$')
        assert check_password_hash(user.password_hash, 'the-old-password') is True

    def test_the_migration_is_committed(self, user):
        user.password_hash = app_bcrypt.generate_password_hash('the-old-password').decode()
        db.session.commit()

        assert user.check_password('the-old-password') is True

        db.session.expire_all()
        assert not db.session.get(User, user.id).password_hash.startswith('$2b$')

    def test_it_does_not_stamp_password_updated_at(self, user):
        """The password did not change, only its hash, so the user's API tokens must survive."""
        user.password_hash = app_bcrypt.generate_password_hash('the-old-password').decode()
        db.session.commit()

        assert user.check_password('the-old-password') is True

        assert user.password_updated_at == SAFE_PASSWORD_UPDATED_AT

    def test_a_wrong_password_against_a_valid_bcrypt_hash_returns_false(self, user):
        original = app_bcrypt.generate_password_hash('the-old-password').decode()
        user.password_hash = original
        db.session.commit()

        assert user.check_password('the-wrong-password') is False

        assert user.password_hash == original
