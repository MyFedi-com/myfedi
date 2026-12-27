"""`ReportConversationForm.reasons_to_string` in app/chat/forms.py: reason ids become one string of their labels."""
import pytest

from app.chat.forms import ReportConversationForm

pytestmark = pytest.mark.usefixtures('site')


def _form(app):
    with app.test_request_context():
        return ReportConversationForm()


def test_one_reason_becomes_its_label(app):
    form = _form(app)

    assert form.reasons_to_string(['7']) == 'Spam'


def test_several_reasons_follow_the_order_they_were_given(app):
    """The ids are given backwards, because in the form's own order either loop order would pass."""
    form = _form(app)

    assert form.reasons_to_string(['14', '2']) == 'Other, Harassment'


def test_an_id_that_matches_no_choice_contributes_nothing(app):
    form = _form(app)

    assert form.reasons_to_string(['7', '999']) == 'Spam'
    assert form.reasons_to_string(['999']) == ''


def test_no_reasons_at_all_is_an_empty_string(app):
    form = _form(app)

    assert form.reasons_to_string([]) == ''


def test_the_joined_string_is_truncated_to_255_characters(app):
    """The column holds 256 characters; all the choices together join to more than that."""
    form = _form(app)
    every_id = [choice[0] for choice in ReportConversationForm.reason_choices]

    result = form.reasons_to_string(every_id)

    assert len(result) == 255
    assert result.startswith('Spam, Harassment')
