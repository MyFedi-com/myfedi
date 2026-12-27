"""app/post/forms.py and app/user/forms.py: the profile validators, the report reasons and the reminder date.

WTForms binds an inline validator by name, `validate_<field>`, and says nothing when no field matches. So one test
scans all of app/ for validators that would never run.
"""
import pytest
from flask_login import login_user
from wtforms.validators import ValidationError

from app import db
from app.models import Site
from app.post.forms import NewReminderForm, ReportPostForm
from app.user.forms import ProfileForm, ReportUserForm
from app.utils import set_setting
from tests.factories import make_instance, make_user
from tests.app_source import app_trees

pytestmark = pytest.mark.usefixtures('site')


def _seed():
    """The local instance and Alice, who is not user 1."""
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    alice = make_user(instance, 'alice', local=True)
    db.session.commit()
    return instance, alice


def _profile_errors(app, user, **data):
    """A validated ProfileForm for one set of field values.

    They are submitted as formdata, not assigned to `.data`: `Optional()` reads `field.raw_data`, so a field set
    through `.data` counts as blank and its inline validator never runs. A user is signed in because validate_email
    reads current_user.
    """
    from werkzeug.datastructures import MultiDict

    fields = MultiDict({
        'title': data.get('title', 'Alice'),
        'email': data.get('email', 'alice@example.com'),
        'matrixuserid': data.get('matrixuserid', ''),
        'timezone': data.get('timezone', 'Europe/London'),
    })
    with app.test_request_context('/'):
        login_user(user)
        form = ProfileForm(formdata=fields, meta={'csrf': False})
        form.validate()
        return form


@pytest.mark.parametrize('value, rejected', [
    ('@alice:matrix.org', False),
    ('  @alice:matrix.org  ', False),
    ('alice:matrix.org', True),
    ('no-at-sign-here', True),
])
def test_a_matrix_id_must_start_with_an_at_sign(app, db_session, value, rejected):
    """The padded row is accepted: the check strips first."""
    instance, alice = _seed()

    form = _profile_errors(app, alice, matrixuserid=value)

    assert (form.matrixuserid.errors != []) is rejected
    if rejected:
        assert 'Matrix user ids start with @' in str(form.matrixuserid.errors[0])


def test_an_empty_matrix_id_is_still_optional(app, db_session):
    instance, alice = _seed()

    form = _profile_errors(app, alice, matrixuserid='')

    assert form.matrixuserid.errors == []


def test_a_matrix_id_of_only_spaces_is_treated_as_blank(app, db_session):
    instance, alice = _seed()

    form = _profile_errors(app, alice, matrixuserid='   ')

    assert form.matrixuserid.errors == []


@pytest.mark.parametrize('value', [None, '', '   '])
def test_the_empty_guard_answers_every_shape_of_blank(app, db_session, value):
    """Called directly: `Optional()` strips too, and stops a blank field before it reaches this validator."""
    instance, alice = _seed()
    with app.test_request_context('/'):
        login_user(alice)
        form = ProfileForm(meta={'csrf': False})
        form.matrixuserid.data = value

        assert form.validate_matrixuserid(form.matrixuserid) is None


def test_the_matrix_validator_is_bound_to_its_field(app, db_session):
    """Asserted on its own, so that a rename fails with a clear reason."""
    instance, alice = _seed()
    with app.test_request_context('/'):
        login_user(alice)
        form = ProfileForm(meta={'csrf': False})

        assert 'matrixuserid' in form._fields
        assert callable(getattr(form, 'validate_matrixuserid', None))


def test_every_inline_validator_names_a_field_that_exists():
    """Decorated methods are skipped, because marshmallow's `@validates_schema` binds by decorator. Any call whose
    name ends in `Field` counts as a field.
    """
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    unwired = []
    for path, _source, tree in app_trees():
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            fields = set()
            for item in node.body:
                if isinstance(item, ast.Assign) and isinstance(item.value, ast.Call):
                    func = item.value.func
                    name = func.id if isinstance(func, ast.Name) else getattr(func, 'attr', '')
                    if name.endswith('Field'):
                        fields.update(t.id for t in item.targets if isinstance(t, ast.Name))
            for item in node.body:
                if (isinstance(item, ast.FunctionDef)
                        and item.name.startswith('validate_')
                        and not item.decorator_list):
                    target = item.name[len('validate_'):]
                    if target and target not in fields:
                        unwired.append(
                            f'{path.relative_to(root).as_posix()}:{item.lineno} '
                            f'{node.name}.{item.name}')

    assert unwired == [], (
        'these inline validators name no field on their own class, so WTForms '
        'never binds them and they never run: ' + '; '.join(unwired))


def test_an_email_used_by_another_account_is_refused(app, db_session):
    instance, alice = _seed()
    other = make_user(instance, 'bob', local=True)
    other.email = 'Bob@example.com'
    db.session.commit()

    assert _profile_errors(app, alice, email='bob@example.com').email.errors == []   # checked by email: not said here

    set_setting('email_verification', False)
    form = _profile_errors(app, alice, email='bob@example.com')
    assert form.email.errors == ['This email address cannot be registered at this time.']


def test_a_users_own_email_is_not_a_conflict(app, db_session):
    instance, alice = _seed()
    alice.email = 'alice@example.com'
    db.session.commit()

    form = _profile_errors(app, alice, email='alice@example.com')

    assert form.email.errors == []


@pytest.mark.parametrize('title, rejected', [
    ('[deleted]', True),
    ('  [DELETED]  ', True),
    ('deleted', False),
    ('Alice', False),
])
def test_the_deleted_display_name_is_reserved(app, db_session, title, rejected):
    """The check strips and lowercases first. The bare word stays allowed."""
    instance, alice = _seed()

    form = _profile_errors(app, alice, title=title)

    assert (form.title.errors != []) is rejected


def test_the_timezone_choices_are_filled_in(app, db_session):
    """The field is declared without choices, so `__init__` must fill them or every submission would be refused."""
    instance, alice = _seed()
    with app.test_request_context('/'):
        login_user(alice)
        form = ProfileForm(meta={'csrf': False})

        # The choices are Olson region names grouped by continent; there is no plain 'UTC'
        assert form.timezone.choices
        every_value = [choice.value for choice in form.timezone.choices]
        assert {choice.optgroup for choice in form.timezone.choices} >= {'Africa', 'Europe'}
        assert 'Europe/London' in every_value
        assert len(every_value) > 100


@pytest.mark.parametrize('form_class', [ReportPostForm, ReportUserForm])
def test_report_reasons_are_joined_in_the_order_they_were_submitted(app, db_session,
                                                                    form_class):
    """The ids are given in reverse, so the form's own order cannot pass."""
    with app.test_request_context('/'):
        form = form_class(meta={'csrf': False})
        default_id, first_label = form.reason_choices[0][0], str(form.reason_choices[0][1])
        third_id, third_label = form.reason_choices[2][0], str(form.reason_choices[2][1])

        result = form.reasons_to_string([third_id, default_id])

    assert result == f'{third_label}, {first_label}'


@pytest.mark.parametrize('form_class', [ReportPostForm, ReportUserForm])
def test_an_unknown_report_reason_contributes_nothing(app, db_session, form_class):
    with app.test_request_context('/'):
        form = form_class(meta={'csrf': False})
        known = form.reason_choices[0][0]

        assert form.reasons_to_string(['999']) == ''
        assert form.reasons_to_string([known, '999']) == str(form.reason_choices[0][1])


@pytest.mark.parametrize('form_class', [ReportPostForm, ReportUserForm])
def test_no_reasons_at_all_is_an_empty_string(app, db_session, form_class):
    with app.test_request_context('/'):
        form = form_class(meta={'csrf': False})

        assert form.reasons_to_string([]) == ''


@pytest.mark.parametrize('form_class', [ReportPostForm, ReportUserForm])
def test_the_joined_reasons_are_truncated_to_the_columns_width(app, db_session,
                                                               form_class):
    """Submitting every choice is the only way past 255 characters."""
    with app.test_request_context('/'):
        form = form_class(meta={'csrf': False})
        every_id = [choice[0] for choice in form.reason_choices]

        result = form.reasons_to_string(every_id)

    assert len(result) == 255


def _remind_error(app, value):
    """The validator's message for one value, or None when it accepts it."""
    with app.test_request_context('/'):
        form = NewReminderForm(meta={'csrf': False})
        form.remind_at.data = value
        try:
            form.validate_remind_at(form.remind_at)
        except ValidationError as error:
            return str(error)
        return None


@pytest.mark.parametrize('value', ['in 2 weeks', 'in 3 days'])
def test_a_reminder_in_the_future_is_accepted(app, db_session, value):
    assert _remind_error(app, value) is None


@pytest.mark.parametrize('value', [
    '2 weeks ago',
    'yesterday',
])
def test_a_reminder_in_the_past_is_refused(app, db_session, value):
    assert _remind_error(app, value) == 'Invalid.'


def test_a_reminder_that_cannot_be_parsed_is_refused(app, db_session):
    """dateparser returns None for a string it cannot read; it does not raise."""
    assert _remind_error(app, 'not a date at all') == 'Invalid.'


def test_a_reminder_that_makes_the_parser_raise_is_refused(app, db_session):
    from unittest.mock import patch

    with patch('dateparser.parse', side_effect=RuntimeError('parser exploded')):
        assert _remind_error(app, 'in 2 weeks') == 'Invalid.'


def test_an_unparseable_reminder_is_refused_by_either_route(app, db_session):
    """The validator's None check is redundant: without it, pendulum raises on None and the `except` gives the same
    message.
    """
    import pendulum

    with pytest.raises(Exception):
        pendulum.instance(None)

    assert _remind_error(app, 'not a date at all') == 'Invalid.'
