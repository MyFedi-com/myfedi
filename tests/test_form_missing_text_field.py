"""A text field that a submitted form leaves out reads as empty text, and not as the None that WTForms 3 leaves there:
the views read text fields as text. DataRequired refuses '' as it refuses None.
"""
from werkzeug.datastructures import ImmutableMultiDict
from wtforms import PasswordField, StringField, TextAreaField
from wtforms.validators import DataRequired

from app.auth.forms import LoginForm


def test_a_text_field_left_out_of_a_post_is_empty_text(app):
    with app.test_request_context('/auth/login', method='POST', data={'password': 'x' * 10}):
        form = LoginForm()
        assert form.user_name.data == ''


def test_a_posted_value_is_still_the_value(app):
    with app.test_request_context('/auth/login', method='POST', data={'user_name': 'someone'}):
        assert LoginForm().user_name.data == 'someone'


def test_a_form_shown_without_a_post_is_as_it_was(app):
    with app.test_request_context('/auth/login', method='GET'):
        assert LoginForm().user_name.data is None


def test_data_required_still_refuses_a_text_field_left_out(app):
    with app.test_request_context('/auth/login', method='POST', data={'password': 'x' * 10}):
        form = LoginForm(meta={'csrf': False})
        assert not form.validate() and 'user_name' in form.errors


def test_every_kind_of_text_field_is_covered():
    for kind in (StringField, TextAreaField, PasswordField):
        field = kind(validators=[DataRequired()]).bind(form=None, name='f', _meta=LoginForm.Meta())
        field.process(ImmutableMultiDict())
        assert field.data == '', kind


# Flask-WTF hands WTForms no form data at all for a POST without a body, so no field reads any.

def test_a_text_field_of_a_post_with_no_form_data_is_empty_text(app):
    with app.test_request_context('/auth/login', method='POST'):
        assert LoginForm().user_name.data == ''


def test_a_post_with_no_form_data_leaves_other_fields_as_they_were(app):
    with app.test_request_context('/auth/login', method='POST'):
        form = LoginForm()
        assert form.low_bandwidth_mode.data is False and form.low_bandwidth_mode.raw_data in (None, [])


def test_a_text_field_built_outside_a_request_is_as_it_was():
    field = StringField().bind(form=None, name='f', _meta=LoginForm.Meta())
    field.process(None)
    assert field.data is None
