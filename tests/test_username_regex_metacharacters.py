"""A user name that holds a regex metacharacter must not let its owner claim a private feed url in somebody else's
namespace.

`apply_feed_url_rules` (app/utils.py) puts the owner's name into the pattern a private feed url must match. Unescaped,
the name `a.b` would accept `myfeed/aXb`, which reads as user `aXb`'s. Escaping is the defence that holds, because a
name stored long ago may hold anything; the admin form's character check only stops new ones.

Every refusal of a foreign namespace is paired with a check that the user keeps their own, or a fix that locked `a.b`
out altogether would pass.
"""
import re

import pytest
from werkzeug.datastructures import MultiDict
from wtforms.validators import ValidationError

from app.admin.forms import AddUserForm
from app.auth.forms import RegistrationForm
from tests.test_apply_feed_url_rules import create_form, local_user

REGEX_ERROR = 'Feed urls can only contain letters, numbers, and underscores.'
CHARSET_ERROR = 'User names can only contain letters, numbers, and underscores.'


def admin_form_errors(app, user_name):
    """What AddUserForm answers for a user name, as (valid, the field's errors). Everything else in the submission is
    valid, so a refusal can only come from the name.
    """
    with app.test_request_context('/'):
        form = AddUserForm(
            formdata=MultiDict({
                'user_name': user_name,
                'email': 'newaccount@example.com',
                'password': 'Str0ngPassw0rd',
                'password2': 'Str0ngPassw0rd',
                'role': '0',
                'ignore_bots': '0',
                'hide_nsfw': '1',
                'hide_nsfl': '1',
            }),
            meta={'csrf': False},
        )
        result = form.validate()
        return result, [str(e) for e in form.user_name.errors]


class TestTheNamespaceClaimIsRefused:
    """User `a.b` claiming `myfeed/aXb`."""

    def test_a_metacharacter_username_cannot_claim_a_foreign_namespace(self, app, db_session):
        viewer = local_user('a.b')

        # The unescaped pattern does match the unrelated segment, so this is a real claim.
        assert re.match(r'^[a-zA-Z0-9_]+(?:/' + viewer.user_name.lower() + ')?$', 'myfeed/aXb')
        assert viewer.user_name.lower() != 'axb'

        result, url_data, errors = create_form(app, viewer, 'myfeed/aXb', False)

        assert result is False
        assert len(errors) == 1
        # The message as well as the count: the refusal of a dash has the same shape.
        assert str(errors[0]) == REGEX_ERROR
        # It already holds a '/', so nothing is appended and it is only lower-cased.
        assert url_data == 'myfeed/axb'


class TestTheLegitimateCaseStillWorks:
    """`a.b` is a real user, and escaping the pattern must not cost them their own namespace."""

    def test_a_metacharacter_user_can_still_claim_their_own_namespace(self, app, db_session):
        viewer = local_user('a.b')
        result, url_data, errors = create_form(app, viewer, 'myfeed/a.b', False)

        assert result is True
        assert errors == []
        assert url_data == 'myfeed/a.b'

    def test_the_append_username_branch_still_produces_a_valid_url(self, app, db_session):
        """With no '/' typed the function appends '/<username>' itself, and must accept what it built."""
        viewer = local_user('a.b')
        result, url_data, errors = create_form(app, viewer, 'MyFeed', False)

        assert url_data == 'myfeed/a.b'
        assert result is True
        assert errors == []


class TestOrdinaryUsernamesAreUnaffected:
    """Escaping a name with nothing to escape changes nothing, either way."""

    def test_an_ordinary_user_can_claim_their_own_namespace(self, app, db_session):
        viewer = local_user('alice')
        result, url_data, errors = create_form(app, viewer, 'myfeed/alice', False)

        assert result is True
        assert errors == []
        assert url_data == 'myfeed/alice'

    def test_an_ordinary_user_cannot_claim_someone_elses(self, app, db_session):
        viewer = local_user('alice')
        result, url_data, errors = create_form(app, viewer, 'myfeed/bob', False)

        assert result is False
        assert len(errors) == 1
        assert str(errors[0]) == REGEX_ERROR
        assert url_data == 'myfeed/bob'


class TestOtherMetacharactersThatBypassed:
    """Each metacharacter reshapes the pattern differently and lets a different foreign url through. '|' is the
    sharpest: it splits the pattern in two, so the url no longer has to do with the user name at all.
    """

    # (username, a foreign url the unescaped pattern wrongly accepted)
    BYPASSES = [
        ('a.b', 'myfeed/aXb'),   # '.' is any character
        ('a+b', 'myfeed/aaab'),  # '+' repeats the preceding 'a'
        ('a*b', 'myfeed/b'),     # '*' makes the preceding 'a' optional
        ('a|b', 'other/a'),      # '|' alternates the whole group away
    ]

    @pytest.mark.parametrize('user_name,foreign_url', BYPASSES)
    def test_the_foreign_url_is_refused(self, app, db_session, user_name, foreign_url):
        viewer = local_user(user_name)
        # The unescaped pattern does accept this pairing, so each row is a live bypass.
        assert re.match(r'^[a-zA-Z0-9_]+(?:/' + user_name + ')?$', foreign_url)

        result, url_data, errors = create_form(app, viewer, foreign_url, False)

        assert result is False
        assert len(errors) == 1
        assert str(errors[0]) == REGEX_ERROR

    @pytest.mark.parametrize('user_name,foreign_url', BYPASSES)
    def test_each_of_them_keeps_their_own_namespace(self, app, db_session, user_name, foreign_url):
        viewer = local_user(user_name)
        result, url_data, errors = create_form(app, viewer, f'myfeed/{user_name}', False)

        assert result is True
        assert errors == []
        assert url_data == f'myfeed/{user_name}'


class TestMetacharactersThatCrashed:
    """'(' and '[' make the unescaped pattern invalid, so `re.match` would raise and the feed form would be a 500."""

    @pytest.mark.parametrize('user_name', ['a(b', 'a[b'])
    def test_an_unbalanced_metacharacter_no_longer_raises(self, app, db_session, user_name):
        viewer = local_user(user_name)
        with pytest.raises(re.error):
            re.match(r'^[a-zA-Z0-9_]+(?:/' + user_name + ')?$', 'myfeed/whatever')

        result, url_data, errors = create_form(app, viewer, 'myfeed/whatever', False)

        assert result is False
        assert len(errors) == 1
        assert str(errors[0]) == REGEX_ERROR

    @pytest.mark.parametrize('user_name', ['a(b', 'a[b'])
    def test_they_keep_their_own_namespace_too(self, app, db_session, user_name):
        viewer = local_user(user_name)
        result, url_data, errors = create_form(app, viewer, f'myfeed/{user_name}', False)

        assert result is True
        assert errors == []
        assert url_data == f'myfeed/{user_name}'


class TestTheAdminFormEnforcesTheCharset:
    """AddUserForm is the admin's way of setting a user name, so it must hold the character rule too."""

    @pytest.mark.parametrize('user_name', ['a.b', 'a+b', 'a*b', 'a|b', 'a(b', 'a[b', 'a b', 'a-b'])
    def test_a_metacharacter_username_is_rejected(self, app, db_session, user_name):
        result, errors = admin_form_errors(app, user_name)

        assert result is False
        assert CHARSET_ERROR in errors

    @pytest.mark.parametrize('user_name', ['alice', 'service_account', 'Feed_Bot_2'])
    def test_an_ordinary_username_is_still_accepted(self, app, db_session, user_name):
        result, errors = admin_form_errors(app, user_name)

        assert errors == []
        assert result is True

    def test_the_at_sign_rule_it_already_had_still_applies(self, app, db_session):
        """'@' is outside the character set as well, but it has a message of its own, which must be the one shown."""
        result, errors = admin_form_errors(app, 'alice@example.com')

        assert result is False
        assert 'User names cannot contain @.' in errors


class TestBothUserCreationPathsShareOneRule:
    """Registration and the admin form refuse the same names in the same words."""

    @pytest.mark.parametrize('user_name', ['a.b', 'a|b', 'a(b'])
    def test_both_forms_refuse_the_same_name_with_the_same_message(self, app, db_session, user_name):
        with app.test_request_context('/'):
            registration = RegistrationForm(meta={'csrf': False})
            registration.user_name.data = user_name
            with pytest.raises(ValidationError) as registration_error:
                registration.validate_user_name(registration.user_name)

            admin = AddUserForm(meta={'csrf': False})
            admin.user_name.data = user_name
            with pytest.raises(ValidationError) as admin_error:
                admin.validate_user_name(admin.user_name)

        assert str(registration_error.value) == CHARSET_ERROR
        assert str(admin_error.value) == CHARSET_ERROR

    @pytest.mark.parametrize('user_name', ['alice', 'service_account'])
    def test_both_forms_accept_the_same_ordinary_name(self, app, db_session, user_name):
        with app.test_request_context('/'):
            registration = RegistrationForm(meta={'csrf': False})
            registration.user_name.data = user_name
            registration.validate_user_name(registration.user_name)

            admin = AddUserForm(meta={'csrf': False})
            admin.user_name.data = user_name
            admin.validate_user_name(admin.user_name)
