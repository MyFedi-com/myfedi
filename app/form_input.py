"""What a web form reads from a request. Flask-WTF fills a submitted form from a JSON body when there is no form data,
through ImmutableMultiDict, with the JSON's values as they are. WTForms leaves the data of a missing text field None.
PieFed's views expect the text a browser posts, so `refuse_json_that_is_not_an_object` patches both libraries:

* a body that is JSON but not an object (a number, a list, a string, null) is a malformed submission: a 400.
* an object is read as a form posts it: each value as text, null as empty, a list as one value per item.
* a text field a submitted form leaves out is '', which DataRequired refuses as it refuses None. So too when the
  submission has no form data at all (a CSRF token in a header and no body): Flask-WTF then hands WTForms no formdata,
  and no field reads any.
"""
import json

from flask import abort, has_request_context, request
from flask_wtf.form import FlaskForm, _Auto, _is_submitted
from werkzeug.datastructures import ImmutableMultiDict
from wtforms.fields.simple import StringField

_flask_wtf_wrap_formdata = FlaskForm.Meta.wrap_formdata
_wtforms_string_process_formdata = StringField.process_formdata
_wtforms_string_process = StringField.process


def _as_posted(value) -> str:
    """One JSON value as the text a form field posts."""
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def _wrap_formdata(self, form, formdata):
    """Replaces FlaskForm.Meta.wrap_formdata: reads a JSON body as posted text, and answers 400 to one that is not an
    object. Anything else goes to Flask-WTF's own.
    """
    if formdata is _Auto and _is_submitted() and not request.files and not request.form and request.is_json:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            abort(400)
        return ImmutableMultiDict([(key, _as_posted(item)) for key, value in body.items()
                                   for item in (value if isinstance(value, list) else [value])])
    return _flask_wtf_wrap_formdata(self, form, formdata)


def _string_process_formdata(self, valuelist):
    """Replaces StringField.process_formdata: a field missing from a submitted form reads as ''."""
    _wtforms_string_process_formdata(self, valuelist)
    if not valuelist and self.data is None:
        self.data = ''


def _string_process(self, formdata, *args, **kwargs):
    """Replaces StringField.process: '' also when the submission had no form data at all, where no field reads any."""
    _wtforms_string_process(self, formdata, *args, **kwargs)
    if self.data is None and has_request_context() and _is_submitted():
        self.data = ''


def refuse_json_that_is_not_an_object() -> None:
    """Install the patches above. The application factory calls it once. They change every FlaskForm, PieFed's and its
    libraries'.
    """
    FlaskForm.Meta.wrap_formdata = _wrap_formdata
    StringField.process_formdata = _string_process_formdata
    StringField.process = _string_process
