from flask_babel import lazy_gettext as _l
from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileRequired
from wtforms import RadioField, StringField, SubmitField, TextAreaField
from wtforms.fields.choices import SelectField, SelectMultipleField
from wtforms.validators import DataRequired, Length, Optional, Regexp

from app.constants import CONTENT_WARNING_MAX, NOTE_MAX
from app.form_choices import select_choices

QUICK_POST_MAX = 250


class ShareLinkForm(FlaskForm):
    which_community = SelectField(_l('Community to post this link to'), validators=[DataRequired()], coerce=int,
                                  render_kw={'class': 'form-select'})
    submit = SubmitField(_l('Next'))


class QuickPostForm(FlaskForm):
    """The quick post box on the "Create post" chooser: a short microblog post, with no title or other options."""

    body = TextAreaField(_l('Quick post'), validators=[DataRequired(), Length(max=QUICK_POST_MAX)],
                         render_kw={'rows': 3, 'maxlength': QUICK_POST_MAX, 'class': 'form-control'})
    submit = SubmitField(_l('Post'))


class NoteForm(FlaskForm):
    """The modern UI's composer: a note in the local microblogs community, with a content warning,
    who sees it, and whether it stays on this server. The server holds the limits; the page's count only helps."""
    body = TextAreaField(_l('What\'s on your mind?'), validators=[DataRequired(), Length(max=NOTE_MAX)],
                         render_kw={'rows': 4, 'maxlength': NOTE_MAX})
    content_warning = StringField(_l('Content warning'), validators=[Optional(), Length(max=CONTENT_WARNING_MAX)],
                                  description=_l('Optional. Readers see this first and open the post to read it.'),
                                  render_kw={'maxlength': CONTENT_WARNING_MAX})
    visibility = RadioField(_l('Who can see it'), choices=select_choices([('public', _l('Anyone')), ('followers', _l('Followers only'))]),
                            default='public', validators=[DataRequired()])
    private_microblog = RadioField(_l('Where'), choices=select_choices([('public', _l('Everywhere it can reach')),
                                                                       ('private', _l('This server only'))]),
                                   validators=[Optional()])
    # Only the author's own accounts count, which shared.post.make_post checks
    # (app.connections.dispatch.record_choices).
    crosspost_to = SelectMultipleField(_l('Also post to'), coerce=int, validate_choice=False, default=[])
    submit = SubmitField(_l('Post'))


class CaptionForm(FlaskForm):
    """A caption file for a video or an episode: WebVTT, its language and how it is named."""
    caption_file = FileField(_l('Caption file (WebVTT)'), validators=[FileRequired()],
                             render_kw={'accept': '.vtt,text/vtt'})
    language = StringField(_l('Language code'), validators=[DataRequired(), Length(max=16),
                                                            Regexp(r'^[a-zA-Z]{2,3}(-[a-zA-Z0-9]{2,8}){0,3}$',
                                                                   message=_l('A language code like en, pt-BR or zh-Hant.'))],
                           description=_l('Like en, fr or pt-BR.'))
    label = StringField(_l('Name shown in the player'), validators=[DataRequired(), Length(max=64)],
                        description=_l('Like English or English (descriptions).'))
    submit = SubmitField(_l('Add captions'))


class ChaptersForm(FlaskForm):
    """A video's or an episode's chapters, one per line as a time and a title."""
    chapters = TextAreaField(_l('Chapters'), validators=[Optional(), Length(max=20000)],
                             description=_l('One per line: a time and a title, like 2:14 Marking out.'),
                             render_kw={'rows': 8})
    save = SubmitField(_l('Save chapters'))
