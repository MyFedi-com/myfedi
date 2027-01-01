import re
from io import BytesIO
from zoneinfo import ZoneInfo

import pytesseract
from PIL import Image, UnidentifiedImageError
from flask import request, g, current_app
from flask_babel import _, lazy_gettext as _l
from slugify import slugify
from flask_login import current_user
from flask_wtf import FlaskForm
from wtforms import Form, StringField, SubmitField, TextAreaField, BooleanField, HiddenField, SelectField, FileField, \
    DateField, IntegerField, DateTimeLocalField, RadioField, FieldList, FormField, SelectMultipleField

from wtforms.validators import ValidationError, DataRequired, Length, Regexp, Optional, URL, NumberRange

from app import domain_config
from app.extensions import db
from app.constants import APPLE_PODCAST_CATEGORIES, COMMUNITY_KIND_DISCUSSION, COMMUNITY_KIND_PODCAST, \
    COMMUNITY_KIND_VIDEO_CHANNEL, DOWNVOTE_ACCEPT_ALL, DOWNVOTE_ACCEPT_MEMBERS, DOWNVOTE_ACCEPT_INSTANCE, \
    DOWNVOTE_ACCEPT_TRUSTED, DOWNVOTE_ACCEPT_NONE, MAX_ALBUM_IMAGES_CEILING
from app.image_cap import MAX_IMAGE_UPLOAD_BYTES
from app.image_shrinker import too_large_to_store
from app.local_names import local_named
from app.models import Blocklist, Community, utcnow, User, Feed, storable_alt_text
from app.storefront import current_storefront
from app.utils import domain_from_url, domain_name_from_url, link_refused, MultiCheckboxField, get_timezones, get_request, is_hex_color, max_album_images
from app.user_names import is_reserved_local_name
from app.url_checks import url_is_parseable, url_is_storable
from app.constants import EVENT_LINK_MAX
from app.form_choices import select_choices

KIND_CHOICES = [(COMMUNITY_KIND_DISCUSSION, _l('Discussion')), (COMMUNITY_KIND_VIDEO_CHANNEL, _l('Video channel')),
                (COMMUNITY_KIND_PODCAST, _l('Podcast'))]
PODCAST_CATEGORY_CHOICES = [('', _l('None'))] + [(category, category) for category in APPLE_PODCAST_CATEGORIES]


def image_upload_too_large(field, uploaded_file) -> bool:
    """The one size check every image upload form shares: records the error on `field` and rewinds the file. Asked before
    anything else reads the file, as a picture over the cap may be shrunk here (app.image_shrinker)."""
    too_large = too_large_to_store(uploaded_file, MAX_IMAGE_UPLOAD_BYTES)
    if too_large:
        error_message = "This image filesize is too large."
        if not isinstance(field.errors, list):
            field.errors = [error_message]
        else:
            field.errors.append(error_message)
    return too_large


class PodcastCategoryMixin:
    """The category a podcast community's RSS feed declares; both community forms carry it."""
    podcast_category = SelectField(_l('Podcast category'), choices=select_choices(PODCAST_CATEGORY_CHOICES), default='',
                                   validators=[Optional()], render_kw={'class': 'form-select'},
                                   description=_l('Used by the RSS feed of a podcast community'))


def refuse_community_address(typed: str) -> tuple[str, str | None]:
    """The address a new local community asks for, checked by the website's create form's rules (AddCommunityForm,
    which calls this) and the C2S API's Create of a Group alike: a leading `/c/` taken off, letters, numbers and
    underscores only, slugified and lower-cased, not reserved, and not already the name of a local community,
    blocklist, person or feed on this domain. Returns the address as it stands when the checks stop, which the form
    shows again, and the words of the rule it breaks, or None when it is free (the address is then as `add_local`
    stores it)."""
    value = typed
    if value.strip().lower().startswith('/c/'):
        value = value.strip()[3:]
    if value.strip() == '':
        return value, _l('Url is required.')
    if '-' in value.strip():
        return value, _l('- cannot be in Url. Use _ instead?')
    # fullmatch: `$` would match before a trailing newline
    if not re.fullmatch(r'^[a-zA-Z0-9_]+$', value):
        return value, _l('Community urls can only contain letters, numbers, and underscores.')
    # Normalised to the exact value add_local stores: after the character rules, which must see what was typed, and
    # before the uniqueness checks, as slugify changes names those rules accept ('__general__').
    value = slugify(value.strip(), separator='_').lower()
    if value == '':
        return value, _l('Url is required.')
    if is_reserved_local_name(value):
        return value, _l('This name is reserved.')
    domain = current_storefront()
    if Community.query.filter(local_named(Community, value.strip(), domain)).first() is not None:
        return value, _l('A community with this url already exists.')
    if Blocklist.query.filter(Blocklist.machine_name == value.strip().lower(), Blocklist.ap_id.is_(None)).first() \
            is not None:
        return value, _l('A blocklist with this url already exists.')
    user = User.query.filter(local_named(User, value.strip(), domain)).first()
    if user is not None:
        return value, _l('This name was used in the past and cannot be reused.') if user.deleted else \
            _l('This name is in use already.')
    if Feed.query.filter(local_named(Feed, value.strip(), domain)).first() is not None:
        return value, _l('This name is in use already.')
    return value, None


class AddCommunityForm(PodcastCategoryMixin, FlaskForm):
    community_name = StringField(_l('Name'), validators=[DataRequired()])
    url = StringField(_l('Url'), validators=[Length(max=50)])
    description = TextAreaField(_l('Description'), validators=[Length(max=10000)])
    posting_warning = StringField(_l('Posting warning'), validators=[Length(max=512)])
    icon_file = FileField(_l('Icon image'), render_kw={'accept': 'image/*'})
    banner_file = FileField(_l('Banner image'), render_kw={'accept': 'image/*'})
    theme = SelectField(_l('Community theme'), coerce=str, render_kw={'class': 'form-select'})
    nsfw = BooleanField(_l('NSFW'))
    nsfl = BooleanField(_l('NSFL'))
    ai_generated = BooleanField(_l('Only AI-generated content'))
    local_only = BooleanField(_l('Local only'))
    private = BooleanField(_l('Private'))
    joining_options = [
        (0, _l('Anyone can join')),
        #(1, _l('Apply to join')),
        (2, _l('Invitation by a member required')),
        (3, _l('Invitation by moderator required')),
        (4, _l('Invitation by owner required')),
    ]
    invitations = SelectField(_l('Joining process'), coerce=int, choices=select_choices(joining_options))
    kind = SelectField(_l('Kind'), choices=select_choices(KIND_CHOICES), default=COMMUNITY_KIND_DISCUSSION,
                       render_kw={'class': 'form-select'})
    publicize = BooleanField(_l('Announce this community to newcommunities@lemmy.world'))
    question_answer = BooleanField(_l('Question & answer community'))
    languages = MultiCheckboxField(_l('Languages'), coerce=int, validators=[Optional()],
                                   render_kw={'class': 'form-multicheck-columns'})
    submit = SubmitField(_l('Create'))

    def validate(self, extra_validators=None):
        if not super().validate():
            return False
        self.url.data, refusal = refuse_community_address(self.url.data)
        if refusal is not None:
            self.url.errors.append(refusal)
            return False
        return True


class EditCommunityForm(PodcastCategoryMixin, FlaskForm):
    title = StringField(_l('Title'), validators=[DataRequired()])
    description = TextAreaField(_l('Description'), validators=[Length(max=10000)])
    posting_warning = StringField(_l('Posting warning'), validators=[Length(max=512)])
    icon_file = FileField(_l('Icon image'), render_kw={'accept': 'image/*'})
    banner_file = FileField(_l('Banner image'), render_kw={'accept': 'image/*'})
    theme = SelectField(_l('Community theme'), coerce=str, render_kw={'class': 'form-select'})
    nsfw = BooleanField(_l('NSFW community'))
    nsfl = BooleanField(_l('NSFL community'))
    ai_generated = BooleanField('Only AI-generated content')
    local_only = BooleanField(_l('Only accept posts from current instance'))
    private = BooleanField(_l('Private'))
    joining_options = [
        (0, _l('Anyone can join')),
        #(1, _l('Apply to join')),
        (2, _l('Invitation by a member required')),
        (3, _l('Invitation by moderator required')),
        (4, _l('Invitation by owner required')),
    ]
    invitations = SelectField(_l('Joining process'), coerce=int, choices=select_choices(joining_options))
    kind = SelectField(_l('Kind'), choices=select_choices(KIND_CHOICES), default=COMMUNITY_KIND_DISCUSSION, validators=[Optional()],
                       render_kw={'class': 'form-select'})
    question_answer = BooleanField(_l('Question & answer community'))
    restricted_to_mods = BooleanField(_l('Only moderators can post'))
    new_mods_wanted = BooleanField(_l('New moderators wanted'))
    downvote_accept_modes = [(DOWNVOTE_ACCEPT_ALL, _l('Everyone')),
                             (DOWNVOTE_ACCEPT_NONE, _l('Nobody')),
                             (DOWNVOTE_ACCEPT_MEMBERS, _l('Community members')),
                             (DOWNVOTE_ACCEPT_INSTANCE, _l('This instance')),
                             (DOWNVOTE_ACCEPT_TRUSTED, _l('Trusted instances')),

                             ]
    downvote_accept_mode = SelectField(_l('Accept downvotes from'), coerce=int, choices=select_choices(downvote_accept_modes),
                                       validators=[Optional()], render_kw={'class': 'form-select'})
    topic = SelectField(_l('Topic'), coerce=int, validators=[Optional()], render_kw={'class': 'form-select'})
    languages = MultiCheckboxField(_l('Languages'), coerce=int, validators=[Optional()],
                                   render_kw={'class': 'form-multicheck-columns'})
    default_hashtag = StringField(_l('Default hashtag on new posts'), validators=[Optional(), Length(max=75)])
    layouts = [('', _l('List')),
               ('masonry', _l('Masonry')),
               ('masonry_wide', _l('Wide masonry'))]
    default_layout = SelectField(_l('Layout'), coerce=str, choices=select_choices(layouts), validators=[Optional()],
                                 render_kw={'class': 'form-select'})
    post_types = [('link', _l('Link')),
                  ('discussion', _l('Discussion')),
                  ('image', _l('Image')),
                  ('video', _l('Video')),
                  ('poll', _l('Poll')),
                  ('event', _l('Event')),
                 ]
    default_post_type = SelectField(_l('Default post type'), coerce=str, choices=select_choices(post_types), validators=[Optional()],
                                 render_kw={'class': 'form-select'})
    url_types = [('friendly', _l('Friendly urls')),
                 ('post_id', _l('Post ids only'))]
    post_url_type = SelectField(_l('Post url structure to use in this community'), choices=select_choices(url_types), coerce=str,
                                validators=[Optional()], render_kw={'class': 'form-select'})
    submit = SubmitField(_l('Save'))


class EditCommunityWikiPageForm(FlaskForm):
    title = StringField(_l('Title'), validators=[DataRequired()])
    slug = StringField(_l('Slug'), validators=[DataRequired()])
    body = TextAreaField(_l('Body'), render_kw={'rows': '10'})
    edit_options = [(0, _l('Moderators')),
                    (1, _l('Trusted accounts')),
                    (2, _l('Community members')),
                    (3, _l('Any account'))
                    ]
    who_can_edit = SelectField(_l('Who can edit'), coerce=int, choices=select_choices(edit_options), validators=[Optional()],
                               render_kw={'class': 'form-select'})
    submit = SubmitField(_l('Save'))


class AddModeratorForm(FlaskForm):
    user_name = StringField(_l('User name'), validators=[DataRequired()])
    submit = SubmitField(_l('Find'))


class EscalateReportForm(FlaskForm):
    reason = StringField(_l('Amend the report description if necessary'), validators=[DataRequired()])
    submit = SubmitField(_l('Escalate report'))


class ResolveReportForm(FlaskForm):
    note = StringField(_l('Note for mod log'), validators=[Optional()])
    also_resolve_others = BooleanField(_l('Also resolve all other reports about the same thing.'), default=True)
    submit = SubmitField(_l('Resolve report'))


class SearchRemoteCommunity(FlaskForm):
    address = StringField(_l('Community address'),
                          render_kw={'placeholder': 'e.g. !name@server', 'autofocus': True, 'autocomplete': 'off'},
                          validators=[DataRequired()])
    submit = SubmitField(_l('Search'))

    def validate(self, extra_validators=None):
        if not super().validate():
            return False
        if self.address.data.strip().lower().startswith(('https://', 'http://')):
            return True
        else:
            if not self.address.data.strip().startswith('!'):
                self.address.errors.append(_l('Address must start with !'))
                return False
            elif '@' not in self.address.data.strip():
                self.address.errors.append(_l('Address must include @'))
                return False
            elif '/' in self.address.data.strip():
                self.address.errors.append(_l('/ cannot be in address'))
                return False
        
        return True


class BanUserCommunityForm(FlaskForm):
    reason = StringField(_l('Reason'), render_kw={'autofocus': True}, validators=[DataRequired()])
    ban_until = DateField(_l('Ban until'), validators=[Optional()])
    delete_posts = BooleanField(_l('Also delete all their posts'))
    delete_post_replies = BooleanField(_l('Also delete all their comments'))
    submit = SubmitField(_l('Ban'))


class FindAndBanUserCommunityForm(FlaskForm):
    user_name = StringField(_l('User name'), validators=[DataRequired()])
    submit = SubmitField(_l('Find'))


class CreatePostForm(FlaskForm):
    communities = SelectField(_l('Community'), validators=[DataRequired()], coerce=int,
                              render_kw={'class': 'form-select',
                                         'hx-get': '/community/community_changed',
                                         'hx-params': '*',
                                         'hx-target': '#communityFlair'})
    title = StringField(_l('Title'), validators=[DataRequired(), Length(min=3, max=255)])
    body = TextAreaField(_l('Body'), validators=[Optional(), Length(min=3, max=50000)], render_kw={'rows': 5, 'class': 'autoresize'})
    tags = StringField(_l('Tags'), validators=[Optional(), Length(min=2, max=5000)])
    flair = MultiCheckboxField(_l('Flair'), coerce=int, validators=[Optional()],
                               render_kw={'class': 'form-multicheck-columns'})
    sticky = BooleanField(_l('Sticky'))
    nsfw = BooleanField(_l('NSFW'))
    # offered only in the local microblogs community (add_post passes show_visibility), and deleted from the edit form:
    # visibility is fixed when the post is created
    visibility = SelectField(_l('Visibility'), choices=select_choices([('public', _l('Public')), ('followers', _l('Followers only'))]),
                             default='public', render_kw={'class': 'form-select'})
    # Offered and deleted as visibility is. A select, not a checkbox: an unticked box sends nothing, and nothing sent
    # means the author's own setting (shared.post.requested_local_only).
    private_microblog = SelectField(_l('Privacy'), choices=select_choices([('public', _l('Public and federated')),
                                                                          ('private', _l('Private: this server only'))]),
                                    default='public', render_kw={'class': 'form-select'})
    nsfl = BooleanField(_l('Gore/gross'))
    ai_generated = BooleanField(_l('AI generated'))
    notify_author = BooleanField(_l('Notify about replies'))
    crosspost_to = SelectMultipleField(_l('Also post to'), coerce=int, validate_choice=False, default=[])
    language_id = SelectField(_l('Language'), validators=[DataRequired()], coerce=int,
                              render_kw={'class': 'form-select'})
    scheduled_for = DateTimeLocalField(_l('Publish at'), validators=[Optional()], format="%Y-%m-%dT%H:%M")
    repeat = SelectField(_l('Repeat'), validators=[Optional()],
                         choices=select_choices([('none', _l('None')), ('daily', _l('Daily')),
                                  ('weekly', _l('Weekly')), ('monthly', _l('Monthly'))]),
                         render_kw={'class': 'form-select'})
    timezone = SelectField(_l('Timezone'), validators=[DataRequired()], render_kw={'id': 'timezone', "class": "form-control"})
    og_image_url = HiddenField()
    submit = SubmitField(_l('Publish'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.timezone.choices = select_choices(get_timezones())

    def validate_nsfw(self, field):
        if g.site.enable_nsfw is False:
            if field.data:
                self.nsfw.errors.append(_l('NSFW posts are not allowed.'))
                return False
        return True

    def validate_nsfl(self, field):
        if g.site.enable_nsfl is False:
            if field.data:
                self.nsfl.errors.append(_l('NSFL posts are not allowed.'))
                return False
        return True

    def validate_scheduled_for(self, field):
        if field.data:
            date_with_tz = field.data.replace(tzinfo=ZoneInfo(self.timezone.data))
            if date_with_tz.astimezone(ZoneInfo('UTC')) < utcnow(naive=False):
                self.scheduled_for.errors.append(_l('Choose a time in the future.'))
                return False
        return True

    def filter_title(self, title):
        if isinstance(title, str):
            title = title.strip()

        return title

class CreateDiscussionForm(CreatePostForm):
    pass


class SubmittedUrlMixin:
    """Checks a submitted URL before it can be stored: that urlparse() can read it, and that its domain is not banned.

    `^https?://` passes 'https://youtube.com[abc', which makes urlparse raise. The domain lookup cannot stand in for
    that test: it returns None both for such a URL and for a host with no Domain row.

    `banned_message` takes the domain name and returns the error; each form words it differently.
    """

    def url_field_is_acceptable(self, field, banned_message) -> bool:
        """Whether `field` may be stored, recording the error on it when not. An empty field passes. Call it from a
        form's validate() or validate_<field>()."""
        if field.data and not url_is_parseable(field.data):
            field.errors.append(_l('This URL could not be understood. Please check it and try again.'))
            return False
        domain = domain_from_url(field.data, create=False)
        if domain and domain.banned:
            field.errors.append(banned_message(domain.name))
            return False
        return True


class EpisodeFieldsMixin:
    """A podcast episode's number, season and explicit flag, for the forms that make one."""
    episode_number = IntegerField(_l('Episode number'), validators=[Optional(), NumberRange(min=1)])
    season = IntegerField(_l('Season'), validators=[Optional(), NumberRange(min=1)])
    explicit = BooleanField(_l('Explicit episode'))


class CreateLinkForm(EpisodeFieldsMixin, SubmittedUrlMixin, CreatePostForm):
    link_url = StringField(_l('URL'), validators=[DataRequired(), Regexp(r'^https?://', message='Submitted links need to start with "http://"" or "https://"')],
                           render_kw={'placeholder': 'https://...',
                                      'hx-get': '/community/check_url_already_posted',
                                      'hx-params': '*',
                                      'hx-target': '#urlUsed'})
    image_alt_text = StringField(_l('Alt text (for links to images)'), validators=[Optional(), Length(min=3, max=1500)])

    def validate_link_url(self, field):
        return self.url_field_is_acceptable(
            field, lambda name: _l("Links to %(domain)s are not allowed.", domain=name))


class MediaUrlOrFileMixin(SubmittedUrlMixin):
    """A form that takes a link or, from a moderator `can_upload_media` admits, a file. `add_post` deletes `image_file`
    for everyone else, so for them only the link counts."""

    def url_or_file_given(self, url_field) -> bool:
        """Whether the form has a link or a file; records the error on `url_field` when it has neither."""
        if url_field.data or ('image_file' in self and self.image_file.data):
            return True
        url_field.errors.append(_l('Give a URL or upload a file.'))
        return False


class CreateVideoForm(MediaUrlOrFileMixin, CreatePostForm):
    video_url = StringField(_l('URL'), validators=[Optional(), Regexp(r'^https?://', message='Submitted links need to start with "http://"" or "https://"')],
                            render_kw={'placeholder': 'https://...'})
    image_file = FileField(_l('Video file (mp4, webm or mov)'), render_kw={'accept': 'video/mp4,video/webm,video/quicktime'})    # do not change from image_file even though this is a video

    def validate(self, extra_validators=None) -> bool:
        if not super().validate(extra_validators):
            return False

        return self.url_or_file_given(self.video_url) and self.url_field_is_acceptable(
            self.video_url, lambda name: _l("Videos from %(domain)s are not allowed.", domain=name))


class CreateAudioForm(EpisodeFieldsMixin, MediaUrlOrFileMixin, CreatePostForm):
    """An audio post: a link, or an uploaded file that becomes a POST_TYPE_LINK post with `extensions.media_type =
    'audio'`."""
    audio_url = StringField(_l('URL'), validators=[Optional(), Regexp(r'^https?://', message='Submitted links need to start with "http://"" or "https://"')],
                            render_kw={'placeholder': 'https://...'})
    image_file = FileField(_l('Audio file (mp3, m4a or ogg)'), render_kw={'accept': 'audio/mpeg,audio/mp4,audio/ogg'})

    def validate(self, extra_validators=None) -> bool:
        """Requires a link or a file, and refuses a link to a banned domain."""
        if not super().validate(extra_validators):
            return False
        return self.url_or_file_given(self.audio_url) and self.url_field_is_acceptable(
            self.audio_url, lambda name: _l("Audio from %(domain)s is not allowed.", domain=name))


def is_chan_screenshot(uploaded_file) -> bool:
    """Whether the chan image filter (an admin setting of the domain the upload is made on) reads `uploaded_file` as a
    4chan screenshot: OCR finds 'Anonymous' and a post number. An SVG, GIF or AVIF (which may be animated) is not read,
    nor is anything once an image detection endpoint is configured."""
    if not uploaded_file or uploaded_file.filename == '' or uploaded_file.filename.endswith(('.svg', '.gif', '.avif')):
        return False
    if not domain_config.here('enable_chan_image_filter'):
        return False
    if current_app.config['CHAN_DETECTION_ENDPOINT'] != '':
        return False   # with a detection endpoint configured the upload is not OCR'd here
    # Do not allow fascist meme content
    try:
        uploaded_file.seek(0)
        image_text = pytesseract.image_to_string(Image.open(BytesIO(uploaded_file.read())).convert('L'))
    except FileNotFoundError:
        image_text = ''
    except UnidentifiedImageError:
        image_text = ''
    except pytesseract.TesseractNotFoundError:
        # raised when the tesseract binary is absent; '' means no markers were found, so the filter is off there
        image_text = ''
    finally:
        uploaded_file.seek(0)
    return 'Anonymous' in image_text and ('No.' in image_text or ' N0' in image_text)  # chan posts usually contain the text 'Anonymous' and ' No.12345'


def gallery_form_pictures(form, post=None) -> list:
    """The gallery form's pictures for edit_post, slot by slot up to max_album_images(): a new upload where one was
    given, else the slot's picture unless its remove box is ticked. The alt text is the slot's; a kept picture with a
    blank one keeps its own."""
    existing = post.gallery_pictures() if post is not None else []
    pictures = []
    for index, entry in enumerate(form.images.entries[:max_album_images()]):
        upload = entry.image_file.data
        alt_text = storable_alt_text((entry.alt_text.data or '').strip())
        if upload and getattr(upload, 'filename', ''):
            pictures.append({'upload': upload, 'alt_text': alt_text})
        elif index < len(existing) and not request.form.get(f'gallery_remove_{index}'):
            pictures.append({'url': existing[index].source_url, 'alt_text': alt_text or existing[index].alt_text})
    return pictures


class CreateImageForm(CreatePostForm):
    image_alt_text = StringField(_l('Alt text'), validators=[Optional(), Length(min=3, max=1500)])
    image_file = FileField(_l('Image'), validators=[DataRequired()], render_kw={'accept': 'image/*'})

    def validate(self, extra_validators=None) -> bool:
        if not super().validate(extra_validators):
            return False

        uploaded_file = request.files.get('image_file')
        if uploaded_file and image_upload_too_large(self.image_file, uploaded_file):
            return False
        if is_chan_screenshot(uploaded_file):
            self.image_file.errors.append("This image is from 4chan.")
            db.session.commit()
            return False
        if self.communities:
            community = db.session.get(Community, self.communities.data)
            if community.is_local() and g.site.allow_local_image_posts is False:
                self.communities.errors.append(_l('Images cannot be posted to local communities.'))
                return False

        return True


class EditImageForm(CreateImageForm):
    image_file = FileField(_l('Image'), validators=[Optional()], render_kw={'accept': 'image/*'})



class GalleryImageForm(Form):
    # A plain wtforms Form: as a FlaskForm each slot would want a CSRF token of its own, which the page never renders,
    # and no gallery would pass validation. The outer form's token covers the slots.
    image_file = FileField(_l('Image'), validators=[Optional()], render_kw={'accept': 'image/*'})
    alt_text = StringField(_l('Alt text'), validators=[Optional(), Length(min=3, max=1500)])


class CreateGalleryForm(CreatePostForm):
    images = FieldList(FormField(GalleryImageForm), min_entries=MAX_ALBUM_IMAGES_CEILING)

    def validate(self, extra_validators=None) -> bool:
        if not super().validate(extra_validators):
            return False

        for entry in self.images.entries[:max_album_images()]:
            upload = entry.image_file.data
            if upload and getattr(upload, 'filename', ''):
                if image_upload_too_large(entry.image_file, upload):
                    return False
                if is_chan_screenshot(upload):
                    entry.image_file.errors.append("This image is from 4chan.")
                    return False

        if self.communities:
            community = db.session.get(Community, self.communities.data)
            if community.is_local() and g.site.allow_local_image_posts is False:
                self.communities.errors.append(_l('Galleries cannot be posted to local communities.'))
                return False

        return True


class CreateEventForm(SubmittedUrlMixin, CreatePostForm):
    start_datetime = DateTimeLocalField(_l('Start'), validators=[DataRequired()], format="%Y-%m-%dT%H:%M")
    end_datetime = DateTimeLocalField(_l('End'), validators=[DataRequired()], format="%Y-%m-%dT%H:%M")
    image_file = FileField(_l('Banner'), validators=[Optional()], render_kw={'accept': 'image/*'})
    more_info_url = StringField(_l('More information link'), validators=[Optional(), Regexp(r'^https?://', message='URLs need to start with "http://"" or "https://"')])
    event_timezone = SelectField(_l('Timezone'), validators=[Optional()],
                           render_kw={'id': 'timezone', "class": "form-control tom-select"})
    join_mode = SelectField(_l('Cost'), validators=[Optional()])
    max_attendees = IntegerField(_l('Maximum number of attendees'))
    online = BooleanField(_l('Online'))
    online_link = StringField(_l('Online link'), validators=[Optional(), Regexp(r'^https?://', message='URLs need to start with "http://"" or "https://"')])
    irl_address = StringField(_l('Address'))
    irl_city = StringField(_l('City'))
    irl_country = StringField(_l('Country'))


    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.event_timezone.choices = select_choices(get_timezones())
        self.join_mode.choices = select_choices([('free', _('Free')), ('donation', _('Donation')), ('paid', _('Paid'))])

    def validate_more_info_url(self, field):
        """Called by WTForms, by its name, for the more_info_url field: see event_link_is_acceptable."""
        return self.event_link_is_acceptable(field)

    def validate_online_link(self, field):
        """Called by WTForms, by its name, for the online_link field: see event_link_is_acceptable."""
        return self.event_link_is_acceptable(field)

    @staticmethod
    def event_link_is_acceptable(field) -> bool:
        """Whether an event's link may be stored, recording the error on `field` when not. An empty field passes.
        Stricter than url_field_is_acceptable, which link, video and audio posts share, and the same as the shared post
        code's refuse_event_links, so the form names the field instead of failing the whole post: refused when longer
        than its column, when a browser would read its host differently from the domain checked (url_is_storable), or
        when no post may link to its domain (link_refused: banned, or a *.pages.dev site while that setting is on)."""
        link = (field.data or '').strip()
        if not link:
            return True
        if len(link) > EVENT_LINK_MAX:
            field.errors.append(_l('Links can be at most %(count)d characters.', count=EVENT_LINK_MAX))
            return False
        if not url_is_storable(link) or domain_name_from_url(link) is None:
            field.errors.append(_l('This URL could not be understood. Please check it and try again.'))
            return False
        if link_refused(link):
            field.errors.append(_l("Links to %(domain)s are not allowed.", domain=domain_name_from_url(link)))
            return False
        return True

    def validate(self, extra_validators=None) -> bool:
        if not super().validate(extra_validators):
            return False

        local_tz = ZoneInfo(self.event_timezone.data)
        local_start = self.start_datetime.data.replace(tzinfo=local_tz)
        local_end = self.end_datetime.data.replace(tzinfo=local_tz)

        # Convert to UTC for comparison with utcnow()
        utc_start = local_start.astimezone(ZoneInfo('UTC'))
        utc_end = local_end.astimezone(ZoneInfo('UTC'))

        # A flag, so that a submitter with two problems is told about both. Errors appended after super().validate() do
        # not change its answer, so the method must return False itself.
        times_are_wrong = False
        if utc_start < utcnow(naive=False):
            self.start_datetime.errors.append(_('This time is in the past.'))
            times_are_wrong = True
        if utc_end < utcnow(naive=False):
            self.end_datetime.errors.append(_('This time is in the past.'))
            times_are_wrong = True

        if self.start_datetime.data > self.end_datetime.data:
            self.start_datetime.errors.append(_('Start must be less than end.'))
            times_are_wrong = True

        if times_are_wrong:
            return False

        # Validate online vs physical event requirements
        if self.online.data:
            # Online event - online_link is required
            if not self.online_link.data or not self.online_link.data.strip():
                self.online_link.errors.append(_l('Online link is required for online events.'))
                return False
        else:
            # Physical event - address, city, and country are required
            if not self.irl_address.data or not self.irl_address.data.strip():
                self.irl_address.errors.append(_l('Address is required for physical events.'))
                return False
            if not self.irl_city.data or not self.irl_city.data.strip():
                self.irl_city.errors.append(_l('City is required for physical events.'))
                return False
            if not self.irl_country.data or not self.irl_country.data.strip():
                self.irl_country.errors.append(_l('Country is required for physical events.'))
                return False

        if 'image_file' in request.files:
            uploaded_file = request.files['image_file']
            if image_upload_too_large(self.image_file, uploaded_file):
                return False
            if self.communities:
                community = db.session.get(Community, self.communities.data)
                if community.is_local() and g.site.allow_local_image_posts is False:
                    self.communities.errors.append(_l('Images cannot be posted to local communities.'))
                    return False

        return True


class CreatePollForm(CreatePostForm):
    mode = SelectField(_l('Mode'), validators=[DataRequired()], choices=select_choices([('single', _l('Voters choose one option')),
                                                                        ('multiple', _l('Voters choose many options'))]),
                       render_kw={'class': 'form-select'})
    finish_choices = [
        ('30m', _l('30 minutes')),
        ('1h', _l('1 hour')),
        ('6h', _l('6 hours')),
        ('12h', _l('12 hours')),
        ('1d', _l('1 day')),
        ('3d', _l('3 days')),
        ('7d', _l('7 days')),
    ]
    finish_in = SelectField(_l('End voting in'), validators=[DataRequired()], choices=select_choices(finish_choices),
                            render_kw={'class': 'form-select'})
    local_only = BooleanField(_l('Accept votes from this instance only'))
    choice_1 = StringField('Choice')  # intentionally left out of internationalization (no _l()) as this label is not used
    choice_2 = StringField('Choice')
    choice_3 = StringField('Choice')
    choice_4 = StringField('Choice')
    choice_5 = StringField('Choice')
    choice_6 = StringField('Choice')
    choice_7 = StringField('Choice')
    choice_8 = StringField('Choice')
    choice_9 = StringField('Choice')
    choice_10 = StringField('Choice')
    choice_11 = StringField('Choice')
    choice_12 = StringField('Choice')
    choice_13 = StringField('Choice')
    choice_14 = StringField('Choice')
    choice_15 = StringField('Choice')

    def validate(self, extra_validators=None) -> bool:
        if not super().validate(extra_validators):
            return False

        # Polls shouldn't be scheduled more than once
        if self.repeat.data in ['daily', 'weekly', 'monthly']:
            self.repeat.errors.append(_l("Polls can't be scheduled more than once"))
            return False

        choices_made = 0
        for i in range(1, 16):
            choice_data = (getattr(self, f"choice_{i}").data or '').strip()
            if choice_data != '':
                choices_made += 1
        if choices_made == 0:
            self.choice_1.errors.append(_l('Polls need options for people to choose from'))
            return False
        elif choices_made <= 1:
            self.choice_2.errors.append(_l('Provide at least two choices'))
            return False
        return True


class ReportCommunityForm(FlaskForm):
    reason_choices = [('1', _l('Breaks instance rules')),
                      ('2', _l('Abandoned by moderators')),
                      ('3', _l('Cult')),
                      ('4', _l('Scam')),
                      ('5', _l('Alt-right pipeline')),
                      ('6', _l('Hate / genocide')),
                      ('7', _l('Other')),
                      ]
    reasons = MultiCheckboxField(_l('Reason'), choices=select_choices(reason_choices))
    description = StringField(_l('More info'), validators=[Length(max=256)])
    report_remote = BooleanField('Also send report to originating instance')
    submit = SubmitField(_l('Report'))

    def reasons_to_string(self, reason_data) -> str:
        result = []
        for reason_id in reason_data:
            for choice in self.reason_choices:
                if choice[0] == reason_id:
                    result.append(str(choice[1]))
        return ', '.join(result)[:255]


class SetMyFlairForm(FlaskForm):
    my_flair = StringField(_l('Flair'), validators=[Optional(), Length(min=0, max=50)])
    submit = SubmitField(_l('Save'))


class DeleteCommunityForm(FlaskForm):
    submit = SubmitField(_l('Delete community'))


class InviteAcceptForm(FlaskForm):
    submit = SubmitField(_l('Accept invitation'))


class RetrieveRemotePost(FlaskForm):
    address = StringField(_l('Full URL'),
                          render_kw={'placeholder': 'e.g. https://lemmy.world/post/123', 'autofocus': True},
                          validators=[DataRequired()])
    submit = SubmitField(_l('Retrieve'))


class InviteCommunityForm(FlaskForm):
    # Invitations go out one mail per line from this instance's own server, and Community.invitations defaults to
    # letting anyone invite, so without a cap an account could send thousands of e-mails.
    MAX_INVITATIONS = 20

    to = TextAreaField(_l('To'), validators=[DataRequired()],
                       render_kw={'placeholder': _l('Email addresses or fediverse handles, one per line'),
                                  'autofocus': True})
    submit = SubmitField(_l('Invite'))

    def validate_to(self, field):
        if ',' in field.data:
            raise ValidationError(_l('Use new lines instead of commas.'))
        recipients = [line.strip() for line in field.data.split('\n') if line.strip()]
        if len(recipients) > self.MAX_INVITATIONS:
            raise ValidationError(
                _l('Please invite no more than %(num)d people at a time.',
                   num=self.MAX_INVITATIONS))
        lines = field.data.split('\n')
        if len(lines) > 50:
            raise ValidationError(_l('Maximum of 50 at a time.'))


class MoveCommunityForm(FlaskForm):
    old_community_locked = BooleanField(_l('The old community is locked'), validators=[DataRequired()])
    post_link = StringField(_l('Move notification post in old community'), validators=[DataRequired()])
    submit = SubmitField(_l('Request move'))


def hex_color_or_empty(form, field):
    """A flair colour is stored as posted, written into the flair's style attribute and federated, so it is a #hex
    colour (app.utils.is_hex_color, as the API's validate_color_code and the inbox's remote_flair_color) or nothing."""
    if field.data and not is_hex_color(field.data):
        raise ValidationError(_l('Choose a colour.'))


class EditCommunityFlairForm(FlaskForm):
    flair = StringField(_l('Flair'), validators=[DataRequired()])
    text_color = StringField(_l('Text color'), validators=[hex_color_or_empty], render_kw={"type": "color"})
    background_color = StringField(_l('Background color'), validators=[hex_color_or_empty], render_kw={"type": "color"})
    blur_images = BooleanField(_l('Blur images and thumbnails for posts with this flair'))
    submit = SubmitField(_l('Save'))


class EditCommunityMembership(FlaskForm):
    block_flair = MultiCheckboxField(_l('Block posts with this flair'), coerce=int, validators=[Optional()],
                                        render_kw={'class': 'form-multicheck-columns'})
    submit = SubmitField(_l('Save'))


class CommunityRssFeedEdit(FlaskForm):
    name = StringField(_l('Name'))
    url = StringField(_l('Url'), validators=[DataRequired(), URL(allow_ip=False)])
    flair = SelectField(_l('Flair'), render_kw={'class': 'form-select'})
    polling_choices = [
        ('30', _l('30 minutes')),
        ('60', _l('1 hour')),
        ('360', _l('6 hours')),
        ('720', _l('12 hours')),
        ('1440', _l('1 day')),
        ('4320', _l('3 days')),
        ('10080', _l('7 days')),
    ]
    check_frequency = SelectField(_l('Polling frequency'), validators=[DataRequired()], choices=select_choices(polling_choices),
                                  render_kw={'class': 'form-select'})
    submit = SubmitField(_l('Save'))


class DeleteCommunityRssFeedForm(FlaskForm):
    submit = SubmitField(_l('Delete RSS feed'))


class InstanceAddPeopleForm(FlaskForm):
    people = TextAreaField(_('Fediverse handles'),
                           render_kw={'placeholder': _l('Fediverse handles, such as @person@example.org, one per line'),
                                      'autofocus': True})
    mastodon_csv = FileField(_l('Mastodon CSV'), render_kw={'accept': 'text/csv'})
    referrer = HiddenField()
    submit = SubmitField(_l('Add people'))
