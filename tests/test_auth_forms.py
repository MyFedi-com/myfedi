"""The registration form's own validators (app/auth/forms.py).

WTForms runs a field's validator chain before its `validate_<name>` method, so a value the chain refuses never reaches
that method. The helpers below call the method directly, on a form whose field data they set, to test it alone.
"""
import pytest
from wtforms.validators import ValidationError

from app import db
from app.auth.forms import LoginForm, RegistrationForm
from app.utils import set_setting
from app.models import Blocklist, Community, Feed, Site, User
from tests.factories import make_community, make_instance, make_local_feed, make_user

pytestmark = pytest.mark.usefixtures('site')


def _seed():
    """A local instance, and the user who takes id 1."""
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    return instance, burn


def _form(app, **data):
    """A RegistrationForm with CSRF off, so that a test can set field data without posting a token. Call it inside a
    request context: FlaskForm reads the request while it is built.
    """
    form = RegistrationForm(meta={'csrf': False})
    for name, value in data.items():
        getattr(form, name).data = value
    return form


def _password_error(app, value):
    """The message validate_password raises for `value`, or None."""
    with app.test_request_context('/'):
        form = _form(app, password=value)
        try:
            form.validate_password(form.password)
        except ValidationError as error:
            return str(error)
        return None


def _user_name_error(app, value):
    """The message validate_user_name raises for `value`, or None."""
    with app.test_request_context('/'):
        form = _form(app, user_name=value)
        try:
            form.validate_user_name(form.user_name)
        except ValidationError as error:
            return str(error)
        return None


def _email_error(app, value):
    """The message validate_real_email raises for `value`, or None."""
    with app.test_request_context('/'):
        form = _form(app, real_email=value)
        try:
            form.validate_real_email(form.real_email)
        except ValidationError as error:
            return str(error)
        return None


def _password_of(length):
    """A password of exactly `length` characters that trips no other rule."""
    password = 'aB3!' + 'x' * (length - 4)
    assert len(password) == length
    return password


@pytest.mark.parametrize('length, rejected', [
    (127, False),
    (128, False),
    (129, True),
    (130, True),
])
def test_the_maximum_password_length_is_the_one_the_form_advertises(app, db_session,
                                                                    length, rejected):
    """The field's title promises a maximum of 128, so 128 must pass and anything longer must not."""
    error = _password_error(app, _password_of(length))

    assert (error is not None) is rejected
    if rejected:
        assert error == 'Maximum password length is 128 characters.'


def test_a_password_at_the_maximum_is_not_rejected_by_the_form_either(app, db_session):
    """The field also carries a Length validator, which must accept 128 too."""
    _seed()
    with app.test_request_context('/'):
        form = _form(app, password=_password_of(128))
        form.password.validate(form)

    assert form.password.errors == []


@pytest.mark.parametrize('password', ['password', '12345678', '1234567890'])
def test_a_common_password_is_refused(app, db_session, password):
    assert _password_error(app, password) == 'This password is too common.'


def test_the_common_password_check_appears_once(app, db_session):
    """The check was once written twice, and the second copy could never fire. Only the source can show such a
    duplicate, so the test counts in it.
    """
    import inspect

    source = inspect.getsource(RegistrationForm.validate_password)

    assert source.count("_l('This password is too common.')") == 1


@pytest.mark.parametrize('password, rejected', [
    ('aaaaaaaa', True),
    ('11111111', True),
    ('aaaaaaab', False),
    ('baaaaaaa', False),
])
def test_a_password_of_one_repeated_character_is_refused(app, db_session, password,
                                                         rejected):
    """The accepted passwords differ from the refused ones in one character, at either end, so a check that skips an end
    fails.
    """
    error = _password_error(app, password)

    assert (error == 'This password is not secure.') is rejected


def test_an_empty_password_is_left_to_the_required_validator(app, db_session):
    """DataRequired refuses an empty password. This validator reads the first character, so it must return before that.
    """
    assert _password_error(app, '') is None


def test_a_password_is_stripped_before_it_is_checked(app, db_session):
    """`User.set_password` and `check_password` strip as well, so every path agrees on what the password is."""
    with app.test_request_context('/'):
        form = _form(app, password='  secretpw  ')
        form.validate_password(form.password)

        assert form.password.data == 'secretpw'


def test_an_ordinary_password_raises_nothing(app, db_session):
    assert _password_error(app, 'aB3!xyzzy') is None


@pytest.mark.parametrize('user_name, message', [
    ('has space', 'User names cannot contain spaces.'),
    ('has@at', 'User names cannot contain @.'),
])
def test_a_user_name_with_a_forbidden_character_is_refused(app, db_session, user_name,
                                                           message):
    _seed()
    assert _user_name_error(app, user_name) == message


def test_a_user_name_is_stripped_before_it_is_checked(app, db_session):
    _seed()
    with app.test_request_context('/'):
        form = _form(app, user_name='  bob  ')
        form.validate_user_name(form.user_name)

        assert form.user_name.data == 'bob'


def test_a_user_name_outside_the_allowed_charset_is_refused(app, db_session):
    """The rule itself is in app/utils.py and is shared with the admin page that creates users."""
    _seed()
    assert _user_name_error(app, 'bad-name!') is not None


@pytest.mark.parametrize('deleted, message', [
    (False, 'An account with this user name already exists.'),
    (True, 'This username was used in the past and cannot be reused.'),
])
def test_a_taken_user_name_is_refused_and_says_which_kind(app, db_session, deleted,
                                                          message):
    """A deleted account's name is never freed, and the message says so."""
    instance, burn = _seed()
    taken = make_user(instance, 'taken', local=True)
    taken.deleted = deleted
    db.session.commit()

    assert _user_name_error(app, 'taken') == message


def test_a_user_name_matching_a_remote_account_is_allowed(app, db_session):
    instance, burn = _seed()
    peer = make_instance('remote.example', software='lemmy')
    make_user(peer, 'elsewhere', local=False)

    assert _user_name_error(app, 'elsewhere') is None


def test_a_user_name_is_matched_without_regard_to_case(app, db_session):
    instance, burn = _seed()
    make_user(instance, 'taken', local=True)

    assert _user_name_error(app, 'TAKEN') == 'An account with this user name already exists.'


def test_a_user_name_that_is_a_local_communitys_name_is_refused(app, db_session):
    _seed()
    make_community('microblogs')

    assert _user_name_error(app, 'microblogs') == 'This name is in use already.'


def test_a_user_name_that_is_a_remote_communitys_name_is_allowed(app, db_session):
    """Only a local community's name is taken."""
    _seed()
    community = make_community('remotecomm')
    community.ap_id = 'remotecomm@peer.example'
    db.session.commit()

    assert _user_name_error(app, 'remotecomm') is None


def test_a_user_name_that_is_a_local_feeds_name_is_refused(app, db_session):
    _seed()
    make_local_feed('localfeed')

    assert _user_name_error(app, 'localfeed') == 'This name is in use already.'


def test_a_user_name_that_is_a_remote_feeds_name_is_allowed(app, db_session):
    _seed()
    feed = make_local_feed('remotefeed')
    feed.ap_id = 'remotefeed@peer.example'
    db.session.commit()

    assert _user_name_error(app, 'remotefeed') is None


def test_a_feeds_name_is_matched_in_any_case(app, db_session):
    """Both the stored name and the typed one are lowered."""
    _seed()
    feed = make_local_feed('MixedCase')
    db.session.commit()

    assert feed.name == 'MixedCase'
    assert _user_name_error(app, 'mixedcase') == 'This name is in use already.'
    assert _user_name_error(app, 'MixedCase') == 'This name is in use already.'


def test_an_unused_user_name_raises_nothing(app, db_session):
    _seed()
    assert _user_name_error(app, 'brandnew') is None


def test_an_email_already_registered_is_refused(app, db_session):
    set_setting('email_verification', False)   # with the check, the form says nothing (test_signup_taken_address.py)
    instance, burn = _seed()
    taken = make_user(instance, 'taken', local=True)
    taken.email = 'taken@example.com'
    db.session.commit()

    assert _email_error(app, 'taken@example.com') == 'This email address cannot be registered at this time.'


def test_an_email_is_matched_without_regard_to_case_or_padding(app, db_session):
    set_setting('email_verification', False)   # with the check, the form says nothing (test_signup_taken_address.py)
    instance, burn = _seed()
    taken = make_user(instance, 'taken', local=True)
    taken.email = 'taken@example.com'
    db.session.commit()

    assert _email_error(app, '  TAKEN@Example.COM  ') is not None


def test_an_unused_email_raises_nothing(app, db_session):
    _seed()
    assert _email_error(app, 'brandnew@example.com') is None


@pytest.mark.parametrize('captcha_enabled, present', [
    (True, True),
    (False, False),
])
def test_the_captcha_field_is_removed_when_the_site_turns_it_off(app, db_session,
                                                                 captcha_enabled, present):
    """This looks in `_fields`, not with `hasattr`: after WTForms deletes a field its name still resolves, to None."""
    from unittest.mock import patch

    _seed()
    with app.test_request_context('/'):
        with patch('app.auth.forms.captcha_enabled', return_value=captcha_enabled):
            form = RegistrationForm(meta={'csrf': False})

        assert ('captcha' in form._fields) is present
        assert ('captcha' in [field.name for field in form]) is present


@pytest.mark.parametrize('value, expected', [
    ('  bob  ', 'bob'),
    ('bob', 'bob'),
    (None, None),
])
def test_the_user_name_filter_strips_only_strings(app, db_session, value, expected):
    """The filter runs before validation, on whatever the field holds."""
    with app.test_request_context('/'):
        form = _form(app)

        assert form.filter_user_name(value) == expected


def test_the_captcha_is_on_when_the_site_has_never_said_otherwise(app, db_session):
    """The test above patches `captcha_enabled` outright, so it cannot see the default. A default of off would drop the
    captcha from every new site.
    """
    from app.models import Settings

    _seed()
    assert Settings.query.filter_by(name='captcha_enabled').first() is None

    with app.test_request_context('/'):
        form = RegistrationForm(meta={'csrf': False})

    assert 'captcha' in form._fields


def test_a_registered_email_is_matched_whatever_case_it_was_stored_in(app, db_session):
    """The other tests store a lowercase address, so only this one notices if the stored side is not lowered."""
    set_setting('email_verification', False)   # with the check, the form says nothing (test_signup_taken_address.py)
    instance, burn = _seed()
    taken = make_user(instance, 'taken', local=True)
    taken.email = 'Taken@Example.COM'
    db.session.commit()

    assert _email_error(app, 'taken@example.com') == 'This email address cannot be registered at this time.'


def test_a_community_name_is_matched_whatever_case_it_was_stored_in(app, db_session):
    """As for the address above: the stored name is lowered too."""
    _seed()
    community = make_community('microblogs')
    community.name = 'MicroBlogs'
    db.session.commit()

    assert _user_name_error(app, 'microblogs') == 'This name is in use already.'


@pytest.mark.parametrize('password', ['aaaaaaaa', 'aaaaaaab', 'baaaaaaa', 'abababab'])
def test_the_repeated_character_check_does_not_depend_on_which_end_it_starts_from(
        app, db_session, password):
    """A password is all one character or it is not, so comparing with the first or the last character gives the same
    answer.
    """
    from app.auth.forms import RegistrationForm as Form

    def all_same_from(seed_index):
        seed = password[seed_index]
        return all(char == seed for char in password)

    assert all_same_from(0) == all_same_from(-1)
    assert (_password_error(app, password) == 'This password is not secure.') is all_same_from(0)


@pytest.mark.parametrize('name', ['spamlist', 'SpamList', ' spamlist '])
def test_a_local_blocklists_name_is_taken_however_it_is_typed(app, db_session, name):
    _seed()
    db.session.add(Blocklist(title='Spam', machine_name='spamlist'))
    db.session.commit()
    assert _user_name_error(app, name) == 'This name is in use already.'


def test_a_remote_blocklists_name_is_free(app, db_session):
    _seed()
    db.session.add(Blocklist(title='Spam', machine_name='spamlist', ap_id='spamlist@peer.example'))
    db.session.commit()
    assert _user_name_error(app, 'spamlist') is None
