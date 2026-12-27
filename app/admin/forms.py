import re

from urllib.parse import urlsplit

from flask_wtf import FlaskForm
from flask_wtf.file import FileAllowed
from slugify import slugify
from sqlalchemy import func
from wtforms import StringField, PasswordField, SubmitField, EmailField, BooleanField, TextAreaField, \
    SelectField, FileField, IntegerField, RadioField, DateField, DecimalField, HiddenField
from wtforms.fields.choices import SelectMultipleField
from wtforms.validators import ValidationError, DataRequired, EqualTo, InputRequired, Length, \
    NumberRange, Optional, Regexp, AnyOf
from flask_babel import _, lazy_gettext as _l

from app.payments.screening import parse_countries
from app.project_links import MAX_LENGTH, UPSTREAM_BUG_REPORT, UPSTREAM_GET_INVOLVED, UPSTREAM_SOURCE, is_web_url
from app.extensions import db
from app.constants import DOWNVOTE_ACCEPT_ALL, DOWNVOTE_ACCEPT_MEMBERS, DOWNVOTE_ACCEPT_INSTANCE, \
    DOWNVOTE_ACCEPT_TRUSTED, DOWNVOTE_ACCEPT_NONE, MAX_ALBUM_IMAGES_CEILING
from app.models import Community, User, CmsPage, Instance, Role, SiteDomain, InstanceInUse, instance_row_to_take
from app.utils import get_setting, REDIRECT_POLICY_ALL_REFERRERS, REDIRECT_POLICY_FEDERATED_SERVERS, \
    REDIRECT_POLICY_SAME_ORIGIN, REDIRECT_POLICY_TRUSTED_SERVERS
from app.user_names import validate_user_name_charset
from app.storefront import REFERRAL_MODE, primary_domain, domain_rows, domain_by_id
from app.local_names import local_named
from app.onion_guard import MAX_POW_DIFFICULTY
from app.form_choices import select_choices
from app.tokens.customizer import origin_of


def web_url_or_blank(form, field):
    """A link the footer and nodeinfo can name: blank (upstream PieFed's) or an http or https URL."""
    field.data = (field.data or '').strip()
    if field.data and not is_web_url(field.data):
        raise ValidationError(_l('Enter an http:// or https:// address, or leave it blank for PieFed\'s.'))


def path_or_web_url_or_blank(form, field):
    """A link a page can name: blank (the default), a path on this site (`/subscribe`) or an http or https URL."""
    field.data = (field.data or '').strip()
    if not field.data:
        return
    on_this_site = field.data.startswith('/') and not field.data.startswith('//') and '\\' not in field.data
    if not on_this_site and not is_web_url(field.data):
        raise ValidationError(_l('Enter a path on this site, such as /subscribe, or an http:// or https:// address, '
                                 'or leave it blank.'))
    if any(char.isspace() or ord(char) < 32 for char in field.data):
        raise ValidationError(_l('An address cannot contain spaces.'))


def no_nul(form, field):
    """PostgreSQL cannot store a NUL character in text: one in a field is invalid input, a form error, never a 500 at
    the commit."""
    if field.data and '\x00' in field.data:
        raise ValidationError(_l('This cannot contain a NUL character.'))


LOGO_EXTENSIONS = ['jpg', 'jpeg', 'png', 'webp', 'svg']


# The header taglines' room: a few dozen lines, each shown whole or cut short to fit the header
TAGLINES_MAX_LENGTH = 4000


class SiteProfileForm(FlaskForm):
    """One domain's profile and look (spec 2026-11-20-multitenant-domain-config MT4): the picked domain's, the default
    domain's included. On a sister domain a blank field is the default domain's value. The logos have no FileAllowed: an
    upload the route will not take is a 400 (`save_logo_upload`), not a form error. The contact address is required of
    the default domain only, which the route checks."""
    name = StringField(_l('Site Name'), validators=[Length(max=256), no_nul])
    description = StringField(_l('Tagline'), validators=[Length(max=256), no_nul])
    taglines = TextAreaField(_l('Header taglines'), validators=[Length(max=TAGLINES_MAX_LENGTH), no_nul],
                             render_kw={'rows': 5})
    logo = FileField(_l('Logo'), validators=[FileAllowed(LOGO_EXTENSIONS, 'Images only!')],
                     render_kw={'accept': 'image/*'})
    remove_logo = BooleanField(_l('Remove the logo'))
    logo_dark = FileField(_l('Logo for dark mode'), validators=[FileAllowed(LOGO_EXTENSIONS, 'Images only!')],
                          render_kw={'accept': 'image/*'})
    remove_logo_dark = BooleanField(_l('Remove the dark mode logo'))
    # Checked by the route: a theme it does not offer, or none posted, keeps the one stored
    default_theme = SelectField(_l('Default theme (both interfaces)'), choices=[], validate_choice=False, render_kw={'class': 'form-select'})
    # The modern UI (modern UI spec §11). Checked by the route against UI_CHOICES and OFFER_CHOICES, as default_theme is
    default_ui = SelectField(_l('Default interface'), choices=[], validate_choice=False, render_kw={'class': 'form-select'})
    offer_modern_ui = SelectField(_l('Offer the modern interface to members'), choices=[], validate_choice=False,
                                  render_kw={'class': 'form-select'})
    show_scores = SelectField(_l('Scores in the modern interface'), choices=[], validate_choice=False,
                              render_kw={'class': 'form-select'})
    additional_css = TextAreaField(_l('Additional CSS'), validators=[no_nul])
    sidebar = TextAreaField(_l('Sidebar'), validators=[no_nul])
    announcement = TextAreaField(_l('Announcement at top of home page'), validators=[no_nul])
    about = TextAreaField(_l('About'), validators=[no_nul])
    legal_information = TextAreaField(_l('Legal information'), validators=[no_nul])
    contact_email = EmailField(_l('General instance contact email address'),
                               validators=[Optional(), Length(min=5, max=255)])
    tos_url = StringField(_l('Terms of service url'), validators=[Length(max=255)])
    source_url = StringField(_l('AGPL compliance URL: where this server\'s source code is'),
                             validators=[Length(max=MAX_LENGTH), web_url_or_blank],
                             render_kw={'placeholder': UPSTREAM_SOURCE})
    bug_report_url = StringField(_l('Bug report URL'), validators=[Length(max=MAX_LENGTH), web_url_or_blank],
                                 render_kw={'placeholder': UPSTREAM_BUG_REPORT})
    get_involved_url = StringField(_l('Get involved URL'), validators=[Length(max=MAX_LENGTH), web_url_or_blank],
                                   render_kw={'placeholder': UPSTREAM_GET_INVOLVED})
    join_url = StringField(_l('Join link'), validators=[Length(max=MAX_LENGTH), path_or_web_url_or_blank],
                           render_kw={'placeholder': '/auth/instance_chooser'})
    submit = SubmitField(_l('Save'))


class CustomThemeForm(FlaskForm):
    """A custom theme's stylesheet (custom themes spec §3.2). Its size cap is config, checked by the route."""
    css = TextAreaField(_l('CSS'), validators=[no_nul], render_kw={'rows': 30, 'class': 'font-monospace',
                                                                  'spellcheck': 'false'})
    submit = SubmitField(_l('Save'))


ADMIN_SCOPE_ROLE_DEFAULT = _l('The role named Staff (the default)')


class CustomizerForm(FlaskForm):
    """The theme customizer's address (modern UI P6, spec §8), on the admin Themes page: an https origin, or empty for
    none. Instance-wide; previews may be framed by this origin alone."""
    customizer_url = StringField(_l('Theme customizer address'), validators=[Optional(), Length(max=200)],
                                 render_kw={'placeholder': 'https://customizer.example'})
    customizer_submit = SubmitField(_l('Save the customizer address'))

    def validate_customizer_url(self, field):
        if field.data and origin_of(field.data) is None:
            raise ValidationError(_l('An https address with no path, such as https://customizer.example.'))


class SiteMiscForm(FlaskForm):
    oauth_admin_role = SelectField(_l("Role for apps' admin scopes"), validators=[Optional()],
                                   choices=select_choices([(0, ADMIN_SCOPE_ROLE_DEFAULT)]),
                                   coerce=lambda value: int(value) if value not in (None, '') else None,
                                   render_kw={'class': 'form-select'},
                                   description=_l('A Mastodon app asking for admin scopes gets them only for people '
                                                  'with this role, and no further than its permissions.'))
    enable_downvotes = BooleanField(_l('Enable downvotes'))
    enable_gif_reply_rep_decrease = BooleanField(_l('Ignore comments that are just a gif reaction'))
    enable_chan_image_filter = BooleanField(_l('Stop local 4chan screenshot posts and notify about remote ones'))
    enable_this_comment_filter = BooleanField(_l('Filter out comments that are simply a form of "this"'))
    meme_comms_low_quality = BooleanField(_l('Meme communities = low-quality'))
    allow_local_image_posts = BooleanField(_l('Allow local image posts'))
    video_upload_options = [('no', _l('No')),
               ('user 1', _l('User ID 1')),
               ('admins', _l('Admins and staff')),
               ('users', _l('Any user')),
               ]
    allow_video_file_uploads = SelectField(_l('Allow video file uploads'), choices=select_choices(video_upload_options),
                                           validators=[DataRequired()], render_kw={'class': 'form-select'})
    allow_audio_file_uploads = SelectField(_l('Allow audio file uploads'), choices=select_choices(video_upload_options),
                                           validators=[DataRequired()], render_kw={'class': 'form-select'})
    max_video_upload_mb = IntegerField(_l('Largest video upload (MB)'),
                                       validators=[Optional(), NumberRange(min=1, max=10240)])
    max_audio_upload_mb = IntegerField(_l('Largest audio upload (MB)'),
                                       validators=[Optional(), NumberRange(min=1, max=10240)])
    redirect_policy_options = [
        (REDIRECT_POLICY_SAME_ORIGIN, _l('This server only (recommended)')),
        (REDIRECT_POLICY_TRUSTED_SERVERS, _l('This server and trusted servers')),
        (REDIRECT_POLICY_FEDERATED_SERVERS, _l('This server and every server we federate with')),
        (REDIRECT_POLICY_ALL_REFERRERS, _l('Any server at all - DANGEROUS, turns this site into an open redirect that phishing links can hide behind')),
    ]
    redirect_policy = SelectField(_l('Send people back to'), choices=select_choices(redirect_policy_options),
                                  validators=[DataRequired()], render_kw={'class': 'form-select'})
    enable_nsfw = BooleanField(_l('Allow NSFW communities'))
    enable_nsfl = BooleanField(_l('Allow NSFL communities and posts'))
    nsfw_country_restriction = TextAreaField(_l('Bar people from these countries from accessing NSFW and NSFL content'))
    community_creation_admin_only = BooleanField(_l('Only admins can create new local communities'))
    reports_email_admins = BooleanField(_l('Notify admins about reports, not just moderators'))
    email_verification = BooleanField(_l('Require new accounts to verify their email address'))
    captcha_enabled = BooleanField(_l('Require CAPTCHA for new account registration'))
    captcha_kinds = [('image', _l('Image: type the characters shown, or listen to them')),
                     ('proof', _l('Proof-of-work: the browser solves a puzzle, or waits 15 seconds without JavaScript'))]
    captcha_kind = SelectField(_l('Registration check'), choices=select_choices(captcha_kinds),
                               validators=[DataRequired()], render_kw={'class': 'form-select'})
    types = [('Open', _l('Open')), ('RequireApplication', _l('Require application')), ('Closed', _l('Closed')),
             (REFERRAL_MODE, _l('Referral code'))]
    registration_mode = SelectField(_l('Registration mode'), choices=select_choices(types), default=1, coerce=str, render_kw={'class': 'form-select'})
    application_question = TextAreaField(_l('Question to ask people applying for an account'))
    # 'staff' is stored as it was; it means the holders of a permission now, which the seeded Staff role holds
    referral_generator_options = [('admins', _l('Admins only')),
                                  ('staff', _l('Admins and holders of "generate referral codes"')),
                                  ('all', _l('All local users'))]
    referral_generators = SelectField(_l('Who can generate referral codes?'),
                                      choices=select_choices(referral_generator_options), coerce=str,
                                      validate_choice=False, render_kw={'class': 'form-select'})   # checked on save
    referral_max_per_code = IntegerField(_l('Max signups per referral code (0 = unlimited)'),
                                         validators=[Optional(), NumberRange(min=0, max=1000000)])
    referral_max_per_user = IntegerField(_l('Max referrals per user, lifetime (0 = unlimited)'),
                                         validators=[Optional(), NumberRange(min=0, max=1000000)])
    registration_approved_email = TextAreaField(_l('Registration approved email'), render_kw={'rows': '5'})
    ban_posts = BooleanField(_l('Manually approve posts by new accounts'))

    choose_topics = BooleanField(_l('Provide a list of topics to subscribe to'))
    filter_selection = BooleanField(_l('Filter setup during onboarding'))
    auto_decline_countries = TextAreaField(_l('Ignore registrations from these countries'))
    auto_decline_referrers = TextAreaField(_l('Block registrations from these referrers (one per line)'))
    ban_check_servers = TextAreaField(_l('Warn if new account banned from these instances'))
    language_id = SelectField(_l('Primary language'), validators=[DataRequired()], coerce=int, render_kw={'class': 'form-select'})
    additional_js = TextAreaField(_l('Additional JS'))
    # InputRequired + NumberRange, not bare IntegerField: admin_misc() does
    # int(form.read_posts_cutoff.data) unguarded, so a submission that omits
    # this key entirely leaves data None and the route raises TypeError. Not
    # DataRequired(), which would reject a legitimate 0.
    read_posts_cutoff = IntegerField(_l('Trim read posts table after this many days'),
                                     validators=[InputRequired(), NumberRange(min=0)])
    max_album_images = IntegerField(_l('Most images in one post'),
                                    validators=[InputRequired(), NumberRange(min=1, max=MAX_ALBUM_IMAGES_CEILING)],
                                    description=_l('Mastodon shows only the first 4.'))
    filters = [('local', _l('Local')),
               ('popular', _l('Popular')),
               ('all', _l('All')),
               ]
    default_filter = SelectField(_l('Default home filter'), choices=select_choices(filters), validators=[DataRequired()], coerce=str,
                                 render_kw={'class': 'form-select'})
    local_feed_all_domains = BooleanField(_l("This server's feeds include every domain on the server"))
    cache_remote_images_locally = BooleanField(_l('Cache remote images locally'))
    enable_report_em_dash_replies = BooleanField(_l('Report comments containing an em dash (—) from newly created users - likely spam / AI.'))
    limit_one_em_report_per_user = BooleanField(_l('Limit em dash reports to just the first occurence per user'))
    log_activitypub_json = BooleanField(_l('Log ActivityPub JSON for debugging'))
    public_modlog = BooleanField(_l('Show moderation actions publicly'))
    private_instance = BooleanField(_l('Private instance - require login to browse'))
    show_inoculation_block = BooleanField(_l('Show Rational Discourse Toolkit in sidebar'))
    allow_default_user_add_remote_community = BooleanField(_l('Allow non-admins to add remote communities'))
    honeypot = BooleanField(_l('Honeypot to block bad crawlers'))
    # Onion login and registration, and registration anywhere the admin picked it (app/onion_guard.py): leading zero bits of the proof-of-work. 0 asks no work, though
    # a challenge or the no-JavaScript wait is still required. Optional: a save that leaves it out keeps the setting.
    onion_pow_difficulty = IntegerField(_l('Proof-of-work difficulty (bits; each one doubles the work)'),
                                        validators=[Optional(), NumberRange(min=0, max=MAX_POW_DIFFICULTY)])
    # Onion remote-media cache (app/onion_media.py), in MiB here and bytes in the settings. Optional like the above.
    # modern UI P5 (MU9, MU18): a remote community whose federated theme is a shipped one takes its token counterpart
    remote_community_themes = BooleanField(_l("In the modern UI, show remote communities in their own theme"))
    remote_image_cache_days = IntegerField(_l("Keep local copies of remote posts' images for this many days (0 = forever)"),
                                           validators=[Optional(), NumberRange(min=0, max=36500)])
    onion_media_cache_mb = IntegerField(_l('Onion media cache size (MB)'),
                                        validators=[Optional(), NumberRange(min=1024, max=1048576)])
    onion_media_image_max_mb = IntegerField(_l('Onion media largest image (MB)'),
                                            validators=[Optional(), NumberRange(min=1, max=100)])
    onion_media_av_max_mb = IntegerField(_l('Onion media largest video or audio file (MB)'),
                                         validators=[Optional(), NumberRange(min=1, max=2048)])

    submit = SubmitField(_l('Save'))


class InstanceChooserForm(FlaskForm):
    enable_instance_chooser = BooleanField(_l('Enable instance chooser'))
    main_instance_list = StringField(_l('Retrieve list of instances from'))
    crawl_known_instances = BooleanField(_l('Publish instance list'))
    elevator_pitch = StringField(_l('One-sentence elevator pitch'), validators=[Length(max=90)])
    number_of_admins = IntegerField(_l('Number of admins with emergency access'))
    financial_stability = BooleanField(_l('Non-admins donate enough to pay for hosting'))
    daily_backups = BooleanField(_l('This instance has automated daily backups'))
    submit = SubmitField(_l('Save'))


class FederationForm(FlaskForm):
    federation_mode = RadioField(_l('Federation mode'), choices=select_choices([
        ('blocklist', _l('Blocklist - deny federation with specified instances')),
        ('allowlist', _l('Allowlist - only allow federation with specified instances'))
    ]), default='blocklist')
    allowlist = TextAreaField(_l('Allow federation with these instances'))
    allowlist_mode = RadioField(_l('Allowlist mode'), choices=select_choices([
        (0, _l('Weak')),
        (1, _l('Strong')),
        (2, _l('Intense'))
    ]), default=0)
    blocklist = TextAreaField(_l('Deny federation with these instances'),
                              description=_l('One instance per line. A reason can follow a #, as in '
                                             '"spam.example # spam waves". Each block keeps its reason and date, and '
                                             'every change is in the modlog.'))
    defederation_subscription = TextAreaField(_l('Auto-defederate from any instance defederated by'))
    blocked_phrases = TextAreaField(_l('Discard all posts, comments and PMs with these phrases (one per line)'))
    blocked_actors = TextAreaField(_l('Discard all posts and comments by users with these words in their name (one per line)'))
    blocked_bio = TextAreaField(_l('Discard all posts and comments by users with these phrases in their bio (one per line)'))
    block_pages_dev = BooleanField(
        _l('Refuse posts that link to pages.dev sites'),
        description=_l('Anyone can put a site on Cloudflare Pages (something.pages.dev) for free, which spammers use too. '
                       'Applies to posts made here and to posts from other servers. A single site can still be banned '
                       'on its domain page when this is off.'))
    hosted_inbox_hosts = TextAreaField(
        _l('Hosting platforms whose inboxes are trusted for any actor (one per line)'),
        description=_l('An actor whose inbox is on another host is refused, unless that host is listed here. '
                       'WordPress.com and micro.blog keep their users\' inboxes on their own hosts.'))
    auto_add_remote_communities = BooleanField(_l('Automatically add new remote communities'))
    cross_origin_delete_delay = IntegerField(
        _l("Seconds to wait before applying a moderator's Delete of a post from another server"),
        validators=[InputRequired(), NumberRange(min=0, max=3600)], default=90)
    require_signed_fetch = BooleanField(
        _l('Require signed fetches (secure mode)'),
        description=_l('Refuse ActivityPub fetches that are not signed by a server this instance already knows. '
                       'Peers must sign their fetches with an actor key this instance already knows, or with their '
                       'server\'s own actor on a server this instance federates with (its key is then fetched once); '
                       'a fetch signed by an unknown actor is refused like an unsigned one. Unsigned fetchers, including some '
                       'crawlers and tools, will be refused. User, community and feed actor documents stay readable '
                       'in a minimal form (inbox, outbox and public key only), so peers can still learn keys. This does not '
                       'make content private: public posts stay readable on web pages, through the API and in RSS '
                       'feeds. The instance actor, WebFinger and NodeInfo stay open.'))
    submit = SubmitField(_l('Save'))


class CloseInstanceForm(FlaskForm):
    announcement = TextAreaField(_l('Closing down announcement for home page'), validators=[DataRequired()])
    # Not 'submit': this form is rendered on the same page as SiteMiscForm, which
    # also has a 'submit' field, and admin_misc() binds both forms to the same
    # request body. A field named 'submit' here makes close_form.submit.data true
    # for an ordinary misc-settings save, so a save that happens to carry an
    # 'announcement' value closes the instance and pauses federation for ten
    # years -- skipping the whole Danger Zone confirmation. PreLoadCommunitiesForm
    # already uses this distinct-name convention for the same reason.
    close_submit = SubmitField(_l('Yes, close my instance'))


class PreLoadCommunitiesForm(FlaskForm):
    communities_num = IntegerField(_l('Number of Communities to add'), default=25)
    pre_load_submit = SubmitField(_l('Add Communities'))


class RemoteInstanceScanForm(FlaskForm):
    remote_url = StringField(_l('Remote Server'), validators=[DataRequired()])
    communities_requested = IntegerField(_l('Number of Communities to add'), default=25)
    minimum_posts = IntegerField(_l('Communities must have at least this many posts'), default=100)
    minimum_active_users = IntegerField(_l('Communities must have at least this many active users in the past week.'), default=100)
    dry_run = BooleanField(_l('Dry Run'))
    remote_scan_submit = SubmitField(_l('Scan'))


class MastodonDirectoryScanForm(FlaskForm):
    """Bulk-follow accounts from a Mastodon instance's public profile directory.

    The user-shaped analogue of RemoteInstanceScanForm: Mastodon has no
    communities, so the two community importers on this page cannot reach it.
    """
    mastodon_url = StringField(_l('Mastodon Server'), validators=[DataRequired()])
    accounts_requested = IntegerField(_l('Number of accounts to follow'), default=25)
    minimum_statuses = IntegerField(_l('Accounts must have posted at least this many times'), default=50)
    minimum_followers = IntegerField(_l('Accounts must have at least this many followers'), default=10)
    exclude_bots = BooleanField(_l('Skip accounts marked as bots'), default=True)
    mastodon_dry_run = BooleanField(_l('Dry Run'))
    mastodon_scan_submit = SubmitField(_l('Scan'))


class ImportExportBannedListsForm(FlaskForm):
    import_file = FileField(_l('Import Bans List Json File'))
    import_submit = SubmitField(_l('Import'))
    export_submit = SubmitField(_l('Export'))


class EditCommunityForm(FlaskForm):
    title = StringField(_l('Title'), validators=[DataRequired()])
    url = StringField(_l('Url'), validators=[DataRequired()])
    description = TextAreaField(_l('Description'))
    icon_file = FileField(_l('Icon image'))
    banner_file = FileField(_l('Banner image'))
    rules = TextAreaField(_l('Rules'))
    nsfw = BooleanField(_l('NSFW community'))
    ai_generated = BooleanField(_l('Only AI-generated content'))
    banned = BooleanField(_l('Banned - no new posts accepted'))
    local_only = BooleanField(_l('Only accept posts from current instance'))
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
    show_popular = BooleanField(_l('Posts can be popular'))
    show_all = BooleanField(_l('Posts show in All list'))
    low_quality = BooleanField(_l("Low quality / toxic - upvotes in here don't add to reputation"))
    options = [(-1, _l('Forever')),
               (7, _l('1 week')),
               (14, _l('2 weeks')),
               (28, _l('1 month')),
               (56, _l('2 months')),
               (84, _l('3 months')),
               (168, _l('6 months')),
               (365, _l('1 year')),
               (730, _l('2 years')),
               (1825, _l('5 years')),
               (3650, _l('10 years')),
             ]
    content_retention = SelectField(_l('Retain content'), choices=select_choices(options), default=1, coerce=int, render_kw={'class': 'form-select'})
    topic = SelectField(_l('Topic'), coerce=int, validators=[Optional()], render_kw={'class': 'form-select'})
    layouts = [('', _l('List')),
               ('masonry', _l('Masonry')),
               ('masonry_wide', _l('Wide masonry'))]
    default_layout = SelectField(_l('Layout'), coerce=str, choices=select_choices(layouts), validators=[Optional()], render_kw={'class': 'form-select'})
    posting_warning = StringField(_l('Posting warning'), validators=[Optional(), Length(min=3, max=512)])
    posting_warning_override = StringField(_l('Posting warning override'), validators=[Optional(), Length(min=0, max=512)])
    languages = SelectMultipleField(_l('Languages'), coerce=int, validators=[Optional()], render_kw={'class': 'form-select'})
    ignore_remote_language = BooleanField(_l('Override remote language setting'))
    ignore_remote_gen_ai = BooleanField(_l('Override remote AI content setting'))
    always_translate = BooleanField(_l('Always show translation icon on posts'))
    can_be_archived = BooleanField(_l('Old posts can be archived'))
    submit = SubmitField(_l('Save'))

    def validate(self, extra_validators=None):
        if not super().validate():
            return False
        # `if self.url.data.strip() == '':` used to stand here. The field
        # carries DataRequired(), which fails on whitespace-only input inside
        # super().validate() above, so that arm could never run.
        # The check below is commented out as PeerTube and NodeBB can both use
        # dashes in their URLs
        #else:
        #    if '-' in self.url.data.strip():
        #        self.url.errors.append(_l('- cannot be in Url. Use _ instead?'))
        #        return False
        return True


class EditTopicForm(FlaskForm):
    name = StringField(_l('Name'), validators=[DataRequired()], render_kw={'title': _l('Human readable name for the topic.')})
    machine_name = StringField(_l('Slug'), validators=[DataRequired()], render_kw={'title': _l('A short and unique identifier that becomes part of the URL.')})
    parent_id = SelectField(_l('Parent topic'), coerce=int, validators=[Optional()], render_kw={'class': 'form-select'})
    show_posts_in_children = BooleanField(_l('Show posts from child topics'), validators=[Optional()])
    countries = TextAreaField(_l('Countries'), validators=[Optional()], render_kw={'title': _l('Use two-letter country codes, one per line.')})
    submit = SubmitField(_l('Save'))


class EditInstanceForm(FlaskForm):
    dormant = BooleanField(_l('Dormant'))
    gone_forever = BooleanField(_l('Gone forever'))
    trusted = BooleanField(_l('Trusted'))
    silenced = BooleanField(_l('Silenced'))
    hide = BooleanField(_l('Hide from instance chooser'))
    popular = BooleanField(_l('Communities become popular when added'))
    posting_warning = TextAreaField(_l('Posting warning'))
    admin_note = TextAreaField(_l('Notes about this instance (only visible to other admins)'))
    inbox = StringField(_l('Inbox'))
    submit = SubmitField(_l('Save'))


class ContactInstanceForm(FlaskForm):
    admin = SelectField(_l('Admin'), coerce=int, validators=[DataRequired()], render_kw={'class': 'form-select'})
    message = TextAreaField(_l('Message'), validators=[DataRequired(), Length(min=1, max=5000)],
                            render_kw={'placeholder': _l('Type a message here...'), 'rows': 3, 'autofocus': 'true'})
    submit = SubmitField(_l('Send'))


class CreateOfflineInstanceForm(FlaskForm):
    domain = StringField(_l('Domain (not including https://)'))
    submit = SubmitField(_l('Save'))

    def validate_domain(self, domain):
        # D1321. The field had no validators at all, so an empty box inserted an
        # Instance with `domain = ''` and `inbox = 'https:///inbox'` -- a row the
        # federation code then treats as a peer. The value is interpolated
        # straight into that URL, so a path or a space in it builds an inbox
        # pointing somewhere else entirely.
        value = domain.data.strip().lower()
        if '/' in value or ' ' in value or '.' not in value:
            raise ValidationError(_l('Enter a domain name, with no https:// and no path'))
        if Instance.query.filter(func.lower(Instance.domain) == value).first():
            raise ValidationError(_l('That instance is already known here'))


# A blocked image's hash is a PDQ hash, 256 bits as text: the bit(256) column refuses anything else, a 500
# (fuzz-routes finding, 2026-11-13), so the form does first.
HASH_BITS = Regexp(r'^[01]*$', message=_l('A hash is 256 characters, each 0 or 1'))


class EditBlockedImageForm(FlaskForm):
    hash = TextAreaField(_l('Hash'), validators=[DataRequired(), Length(min=256, max=256), HASH_BITS])
    file_name = StringField(_l('Filename'), validators=[Optional(), Length(max=256)])
    note = StringField(_l('Note'), validators=[Optional(), Length(max=256)])
    submit = SubmitField(_l('Save'))


class AddBlockedImageForm(FlaskForm):
    url = StringField(_l('Url'), validators=[Optional()])
    hash = TextAreaField(_l('Hash'), validators=[Optional(), Length(min=256, max=256), HASH_BITS])
    file_name = StringField(_l('Filename'), validators=[Optional(), Length(max=256)])
    note = StringField(_l('Note'), validators=[Optional(), Length(max=256)])
    submit = SubmitField(_l('Save'))

    def validate(self, extra_validators=None):
        if not super().validate(extra_validators):
            return False
        if bool(self.url.data.strip()) == bool(self.hash.data.strip()):   # the page asks for one, not both
            self.url.errors.append(_l('Provide the url of an image or the hash (and file name) of it, but not both.'))
            return False
        return True


class AddUserForm(FlaskForm):
    user_name = StringField(_l('User name'), validators=[DataRequired(), Length(max=50)],
                            render_kw={'autofocus': True, 'autocomplete': 'off'})
    email = StringField(_l('Email address'), validators=[Optional(), Length(max=255)])
    password = PasswordField(_l('Password'), validators=[DataRequired(), Length(min=8, max=50)],
                             render_kw={'autocomplete': 'new-password'})
    password2 = PasswordField(_l('Repeat password'), validators=[DataRequired(), EqualTo('password')])
    about = TextAreaField(_l('Bio'), validators=[Optional(), Length(min=3, max=5000)])
    matrix_user_id = StringField(_l('Matrix User ID'), validators=[Optional(), Length(max=255)])
    profile_file = FileField(_l('Avatar image'))
    banner_file = FileField(_l('Top banner image'))
    bot = BooleanField(_l('This profile is a bot'))
    reposter = BooleanField(_l('This profile is a reposter'))
    verified = BooleanField(_l('Email address is verified'))
    banned = BooleanField(_l('Banned'))
    newsletter = BooleanField(_l('Subscribe to email newsletter'))
    hide_type_choices = [(0, _l('Show')),
                         (1, _l('Hide completely')),
                         (2, _l('Blur')),
                         (3, _l('Make semi-transparent'))]
    ignore_bots = SelectField(_l('Posts by bots'), choices=select_choices(hide_type_choices),
                                 default=0, coerce=int, render_kw={'class': 'form-select'})
    hide_nsfw = SelectField(_l('NSFW posts'), choices=select_choices(hide_type_choices), default=1,
                            coerce=int, render_kw={'class': 'form-select'})
    hide_nsfl = SelectField(_l('NSFL posts'), choices=select_choices(hide_type_choices), default=1,
                            coerce=int, render_kw={'class': 'form-select'})

    site_domain = SelectField(_l('Domain'), choices=[], coerce=int, render_kw={'class': 'form-select'})
    # Grants are Admin's alone (RB5): the page shows these to an admin only, and the route refuses them from anyone else
    grants = SelectMultipleField(_l('Roles to grant'), choices=[], coerce=int, validators=[Optional()],
                                 render_kw={'class': 'form-select'})
    submit = SubmitField(_l('Save'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.grants.choices = select_choices([(role.id, role.name)
                                              for role in Role.query.order_by(Role.built_in.desc(), Role.name)])
        rows = [row for row in domain_rows() if row.id is not None]
        # 0 stands for the synthesised default of an install whose site_domain table is empty
        self.site_domain.choices = select_choices([(row.id, row.domain) for row in rows] or [(0, primary_domain().domain)])
        if self.site_domain.data is None:
            self.site_domain.data = primary_domain().id or 0

    def validate_email(self, email):
        user = User.query.filter(func.lower(User.email) == func.lower(email.data.strip())).first()
        if user is not None:
            raise ValidationError(_l('An account with this email address already exists.'))

    def validate_user_name(self, user_name):
        # D1402. Stripped FIRST, as `RegistrationForm.validate_user_name` does: the
        # route stores `form.user_name.data` verbatim (app/admin/routes.py:2125), so
        # surrounding whitespace reached the column and every actor url built from it.
        # The two paths create the same kind of row and now normalise the same way.
        user_name.data = user_name.data.strip()
        if '@' in user_name.data:
            raise ValidationError(_l('User names cannot contain @.'))
        # The same charset self-registration enforces, not a more permissive
        # admin variant: an admin-created user is an ordinary local User row
        # downstream, and app/utils.py's apply_feed_url_rules interpolates
        # user_name into a regex. See validate_user_name_charset.
        validate_user_name_charset(user_name)
        # the account is created on the domain the picker names; an empty picker is the primary domain
        domain = domain_by_id(self.site_domain.data or None)
        user = User.query.filter(local_named(User, user_name.data.strip(), domain)).first()
        if user is not None:
            if user.deleted:
                raise ValidationError(_l('This username was used in the past and cannot be reused.'))
            else:
                raise ValidationError(_l('An account with this user name already exists.'))
        community = Community.query.filter(local_named(Community, user_name.data.strip(), domain)).first()
        if community is not None:
            raise ValidationError(_l('A community with this name exists so it cannot be used for a user.'))

    def validate_password(self, password):
        # `if not password.data: return` used to stand here. The field carries
        # DataRequired(), which fails before any of this runs, so there is no
        # empty password for it to let through -- an admin creating an account
        # must set one.
        password.data = password.data.strip()
        if password.data == 'password' or password.data == '12345678' or password.data == '1234567890':
            raise ValidationError(_l('This password is too common.'))

        first_char = password.data[0]  # the first character in the string

        all_the_same = True
        # Compare all characters to the first character
        for char in password.data:
            if char != first_char:
                all_the_same = False
        if all_the_same:
            raise ValidationError(_l('This password is not secure.'))

        # The 'too common' check that used to be repeated here is gone: the
        # identical one at the top of this method has already raised for every
        # value it could match.


class EditUserForm(FlaskForm):
    bot = BooleanField(_l('This profile is a bot'))
    bot_override = BooleanField(_l('Flag their posts as from a bot'))
    reposter = BooleanField(_l('This profile is a reposter'))
    reposter_override = BooleanField(_l('Flag their posts as from a reposter (bot)'))
    suppress_crossposts = BooleanField(_l('Suppress cross-posts'))
    verified = BooleanField(_l('Email address is verified'))
    banned = BooleanField(_l('Banned'))
    ban_posts = BooleanField(_l('Ban posts'))
    ban_comments = BooleanField(_l('Ban comments'))
    ban_votes = BooleanField(_l('Ban votes'))
    login_disabled = BooleanField(_l('Login disabled'))
    sensitized = BooleanField(_l('Mark everything they post sensitive'))
    can_send_pm = BooleanField(_l('Can send PMs'))
    hide_type_choices = [(0, _l('Show')),
                         (1, _l('Hide completely')),
                         (2, _l('Blur')),
                         (3, _l('Make semi-transparent'))]
    hide_nsfw = SelectField(_l('NSFW posts'), choices=select_choices(hide_type_choices), default=1,
                            coerce=int, render_kw={'class': 'form-select'})
    hide_nsfl = SelectField(_l('NSFL posts'), choices=select_choices(hide_type_choices), default=1,
                            coerce=int, render_kw={'class': 'form-select'})
    remove_avatar = BooleanField(_l('Remove avatar'))
    remove_banner = BooleanField(_l('Remove banner'))
    admin_note = TextAreaField(_l('Notes about this user (only visible to other admins)'))
    submit = SubmitField(_l('Save'))


class IpBlockForm(FlaskForm):
    ip = StringField(_l('IP address'), validators=[DataRequired(), Length(max=50)])
    comment = StringField(_l('Note'), validators=[Length(max=150)])
    submit = SubmitField(_l('Block address'))


class EmailDomainBlockForm(FlaskForm):
    domain = StringField(_l('E-mail domain'), validators=[DataRequired(), Length(max=255)])
    submit = SubmitField(_l('Block domain'))


class EmailBlockForm(FlaskForm):
    email = StringField(_l('E-mail address'), validators=[DataRequired(), Length(max=255)])
    submit = SubmitField(_l('Block address'))


class WarnUserForm(FlaskForm):
    text = TextAreaField(_l('Warning'), validators=[DataRequired(), Length(max=5000)])
    submit = SubmitField(_l('Send warning'))


class RoleForm(FlaskForm):
    """A role's name, description and listing (RB17). Its permissions are the `permissions` checkboxes, one per
    catalogue entry, read with `request.form.getlist` so that a group needs no JavaScript to tick."""
    name = StringField(_l('Name'), validators=[DataRequired(), Length(max=50)])
    description = TextAreaField(_l('Description'), validators=[Length(max=512)], render_kw={'rows': 2})
    listed_publicly = BooleanField(_l('Show this role on the profiles of those who hold it'))
    listed_on_about = BooleanField(_l("Name those who hold it as the site's moderators, on the About page and in apps"))
    submit = SubmitField(_l('Save'))


class GrantForm(FlaskForm):
    """A grant (RB1, RB11). On a role's page the user is named; on a user's page the role is chosen."""
    user = StringField(_l('User name'), validators=[Optional(), Length(max=255)])
    role = SelectField(_l('Role'), choices=[], coerce=int, validators=[Optional()], render_kw={'class': 'form-select'})
    expires = DateField(_l('Expires (start of the day, UTC)'), validators=[Optional()])
    submit = SubmitField(_l('Add grant'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Nothing chosen by default: the first role is Admin, one click away from making somebody one
        self.role.choices = select_choices([(0, _('Choose a role'))] + [(role.id, role.name) for role in
                                            Role.query.order_by(Role.built_in.desc(), Role.name)])


class ExpiryForm(FlaskForm):
    expires = DateField(_l('Expires (start of the day, UTC)'), validators=[Optional()])
    submit = SubmitField(_l('Set expiry'))


class MoveCommunityForm(FlaskForm):
    new_url = StringField(_l('New url'), validators=[DataRequired()])
    new_owner = BooleanField(_l('Set new owner'))
    submit = SubmitField(_l('Submit'))

    def validate_new_url(self, new_url):
        # D1319. This compared the RAW value while the route slugifies it before
        # writing, so 'My Community' passed the check and then collided with the
        # local `my_community` at the database -- `UniqueViolation` on
        # `ix_community_ap_profile_id`, a 500. The check has to run the same
        # transform the route does.
        name = slugify(new_url.data, separator='_').lower()
        existing_community = Community.query.filter(local_named(Community, name, primary_domain())).first()
        if existing_community:
            raise ValidationError(_l('A local community at that url already exists'))


class CmsPageForm(FlaskForm):
    url = StringField(_l('URL path'), validators=[DataRequired(), Length(max=100)], 
                      render_kw={'placeholder': _l('e.g., /about-us')})
    title = StringField(_l('Page title'), validators=[DataRequired(), Length(max=255)])
    body = TextAreaField(_l('Content (Markdown)'), validators=[DataRequired()], 
                        render_kw={'rows': 15, 'placeholder': _l('Write your content in Markdown format...')})
    in_header = BooleanField(_l('Link to this page in the header'))
    in_footer = BooleanField(_l('Link to this page in the footer'))
    show_sidebar = BooleanField(_l('Show the site sidebar on this page'))
    members_only = BooleanField(_l('Only logged-in members can see this page'))
    submit = SubmitField(_l('Save'))

    def __init__(self, original_page=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.original_page = original_page

    def validate_url(self, url):
        if not url.data.startswith('/'):
            url.data = '/' + url.data
        # Browsers read both of these as another site's address, and the page's link would go there.
        if url.data.startswith('//') or '\\' in url.data:
            raise ValidationError(_l('A page URL must be a path on this site.'))

        # Check if another page already uses this URL (excluding the current page if editing)
        existing_page = CmsPage.query.filter_by(url=url.data).first()
        if existing_page and (not self.original_page or existing_page.id != self.original_page.id):
            raise ValidationError(_l('A page with this URL already exists.'))


class StripeCredentialsForm(FlaskForm):
    # Password fields never render their value, which M1 requires: a stored credential can be replaced, never read
    secret_key = PasswordField(_l('Stripe secret key'), validators=[Optional(), Length(max=255)],
                               render_kw={'autocomplete': 'off'})
    webhook_secret = PasswordField(_l('Stripe webhook signing secret'), validators=[Optional(), Length(max=255)],
                                   render_kw={'autocomplete': 'off'})
    enabled = BooleanField(_l('Stripe is enabled'), default=True)
    save_stripe = SubmitField(_l('Save'))


class MembershipForm(FlaskForm):
    """Paid membership on the primary domain (spec 2026-11-15-paid-membership-design.md, plan M1, M8)."""
    membership = BooleanField(_l('Joining this site needs a subscription'),
                              description=_l('Accounts made before this is turned on stay free for good, as do admins '
                                             'and anyone holding a role.'))
    membership_offer_id = SelectField(_l('Its tiers are the subscriptions in the group of'), coerce=int, choices=[],
                                      validators=[Optional()], render_kw={'class': 'form-select'},
                                      description=_l('This one is preselected; any subscription in its group may be chosen.'))
    membership_grace_days = IntegerField(_l('Days of access after a subscription ends'), default=3,
                                         validators=[DataRequired(), NumberRange(min=1, max=3650)])
    save_membership = SubmitField(_l('Save'))


class ReferralBenefitForm(FlaskForm):
    """What a member's referral code gives (plan 2026-11-16 R1-R3): its choices are made by the route."""
    benefit = SelectField(_l('Joining with it gives'), choices=[], render_kw={'class': 'form-select'})
    periods = IntegerField(_l('Number of units of a gift (blank for one)'),
                           description=_l("Each unit is one billing period of the tier: a month, or a year."),
                           validators=[Optional(), NumberRange(min=1, max=120)])


class DefaultBenefitForm(ReferralBenefitForm):
    save_default = SubmitField(_l('Save'))


class OrganizerRewardForm(FlaskForm):
    """The organizer referral reward (spec 2026-12-17 D1): its choices are made by the route."""
    offers = SelectMultipleField(_l('Qualifying tiers (none turns the reward off)'), choices=[], coerce=int,
                                 validators=[Optional()], render_kw={'class': 'form-select'})
    threshold = IntegerField(_l('Paying referred members needed for a free tier'),
                             validators=[InputRequired(), NumberRange(min=1, max=1000000)])
    code_quota = IntegerField(_l('Signups per referral code for a member of a qualifying tier'),
                              validators=[InputRequired(), NumberRange(min=1, max=1000000)])
    lifetime_cap = IntegerField(_l('Lifetime referrals for a member of a qualifying tier (0 = unlimited)'),
                                validators=[InputRequired(), NumberRange(min=0, max=1000000)])
    save_organizer = SubmitField(_l('Save'))


class ReferralCodeForm(ReferralBenefitForm):
    max_uses = IntegerField(_l('How many may use it (blank for any number)'),
                            validators=[Optional(), NumberRange(min=1, max=1000000)])
    expires_at = DateField(_l('Last day it can be used'), validators=[Optional()])
    active = BooleanField(_l('Can be used'), default=True)
    save_code = SubmitField(_l('Save'))


class GiftCodeForm(FlaskForm):
    """A code: a free period of a tier (paid membership G6), or percent or an amount off a first payment (phase 3 D7).
    What each kind needs is checked by the route; a code's kind never changes once made."""
    code = StringField(_l('Code'), validators=[Optional(), Length(max=64)],
                       description=_l('Leave empty to have one made. One you type needs at least 8 characters, so it '
                                      'cannot be guessed.'))
    kind = SelectField(_l('What it gives'), default='gift', validate_choice=False, render_kw={'class': 'form-select'},
                       choices=select_choices([('gift', _l('A free period of a tier')),
                                               ('percent', _l('Percent off a first payment')),
                                               ('amount', _l('An amount off a first payment'))]))
    offer_id = SelectField(_l('Tier (for a discount: the one offer it is for, or any)'), coerce=int, choices=[],
                           render_kw={'class': 'form-select'})
    periods = IntegerField(_l('Number of units of a gift'), default=1,
                           description=_l("Each unit is one billing period of the tier: a month, or a year."),
                           validators=[Optional(), NumberRange(min=1, max=120)])
    percent = IntegerField(_l('Percent off'), validators=[Optional(), NumberRange(min=1, max=99)])
    amount = DecimalField(_l('Amount off'), places=None, validators=[Optional(), NumberRange(min=0.01, max=1000000)])
    max_uses = IntegerField(_l('How many may use it (blank for any number)'),
                            validators=[Optional(), NumberRange(min=1, max=1000000)])
    expires_at = DateField(_l('Last day it can be used'), validators=[Optional()])
    active = BooleanField(_l('Can be used'), default=True)
    user_name = StringField(_l('For member'), validators=[Optional(), Length(max=255)],
                            description=_l("A local account's user name. The code is listed on their referral page for "
                                           "them to hand out. Leave empty for nobody's."))
    save_code = SubmitField(_l('Save'))


class ComplimentaryForm(FlaskForm):
    """Complimentary membership for one account (plan 2026-11-15-complimentary-membership.md, K6)."""
    grant = SubmitField(_l('Give complimentary membership'))
    end = SubmitField(_l('End complimentary membership'))


class EndRefundedForm(FlaskForm):
    """Ending a paid plan whose payment was refunded in full where the provider does not tell us (refund policy
    2026-12-18). The box guards against a slip: ending a plan cannot be undone."""
    confirm = BooleanField(_l('Its payment was refunded in full'), validators=[DataRequired()])
    submit = SubmitField(_l('End this plan now'))


class PaymentSettingsForm(FlaskForm):
    retention_days = IntegerField(_l('Remove the account link from settled payments after this many days'),
                                  validators=[Optional(), NumberRange(min=1, max=36500)])
    save_settings = SubmitField(_l('Save'))


# How an offer's title groups it with a tier's others where people sign up (app/payments/tier_choice.py)
TIER_TITLE = _l('Signing up asks for the tier, period and payment method separately if the titles of a tier\'s offers are '
                'alike up to the first comma or bracket, as in Gold, monthly (Card).')


class OfferForm(FlaskForm):
    title = StringField(_l('Title'), validators=[DataRequired(), Length(max=255)], description=TIER_TITLE)
    price_id = StringField(_l('Stripe price ID'), validators=[DataRequired(), Length(max=255)],
                           render_kw={'placeholder': 'price_...'})
    offer_group = StringField(_l('Group'), validators=[DataRequired(), Length(max=50)], default='plans')
    grants_donor = BooleanField(_l('Grants the Donor label'), default=True)
    donor_days = IntegerField(_l('For one-off payments: how many days the label lasts (blank for good)'),
                              validators=[Optional(), NumberRange(min=1, max=36500)])
    position = IntegerField(_l('Position'), validators=[Optional(), NumberRange(min=0, max=100000)], default=0)
    active = BooleanField(_l('Offered to members'), default=True)
    domains = SelectMultipleField(_l('Domains (none means all)'), choices=[], coerce=int, validators=[Optional()])
    save = SubmitField(_l('Save'))


class LinkOfferForm(FlaskForm):
    title = StringField(_l('Title'), validators=[DataRequired(), Length(max=255)])
    url = StringField(_l('Address'), validators=[DataRequired(), Length(max=1024)],
                      render_kw={'placeholder': 'https://...'})
    position = IntegerField(_l('Position'), validators=[Optional(), NumberRange(min=0, max=100000)], default=0)
    active = BooleanField(_l('Show this link'), default=True)
    domains = SelectMultipleField(_l('Domains (none means all)'), choices=[], coerce=int, validators=[Optional()])
    save = SubmitField(_l('Save'))

    def validate_url(self, field):
        parts = urlsplit(field.data.strip())
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            raise ValidationError(_l('This must be a web address starting with https:// or http://.'))
        field.data = field.data.strip()


class EmojiForm(FlaskForm):
    token = StringField(_l('Token or character'), validators=[DataRequired(), Length(max=20)],
                        render_kw={'placeholder': _l('e.g., :happy: or a single character like 👍')})
    url = StringField(_l('URL'), validators=[Optional(), Length(max=1024)],
                      render_kw={'placeholder': _l('e.g. https://...')})
    aliases = StringField(_l('Keywords'), validators=[Optional(), Length(max=100)])
    category = StringField(_l('Category'), validators=[DataRequired(), Length(max=20)])
    submit = SubmitField(_l('Save'))


class EmojiFilterForm(FlaskForm):
    filter = TextAreaField(_l('Filter'), validators=[Length(max=1000)])
    submit = SubmitField(_l('Save'))


class TopicImportForm(FlaskForm):
    import_file = FileField(_l('Json file that was exported from another instance'), validators=[DataRequired()])
    import_submit = SubmitField(_l('Import'))


_DOMAIN_CHARS = re.compile(r'[a-z0-9.-]+')


class MakeDefaultDomainForm(FlaskForm):
    """Confirms making a domain the default domain (spec 2026-12-05-default-domain-design.md, DD4)."""
    submit = SubmitField(_l('Make it the default domain'))


class SiteDomainForm(FlaskForm):
    domain = StringField(_l('Domain'), validators=[DataRequired(), Length(max=255)],
                         description=_l('A host name only: no scheme, no port.'))
    # https only, not a choice: the web is https-only. An onion host is stored as http whatever this says (Tor
    # encrypts it, and onion services have no public certificates), by the route that adds the row.
    scheme = HiddenField(default='https', validators=[AnyOf(['https'])])
    federates = BooleanField(_l('Federates'), default=False,
                             description=_l('Fixed once the domain has accounts or communities.'))
    registration_mode = SelectField(_l('Who may register'), default='',
                                    choices=select_choices([('', _l("As the default domain's registration mode")),
                                                            ('Closed', _l('Closed'))]),
                                    description=_l('A paid domain is set up on its Misc page, once it is added.'))
    submit = SubmitField(_l('Add domain'))

    def validate_federates(self, field):
        """An onion host is never published to another server (`models.refuse_a_federating_onion`)."""
        if field.data and (self.domain.data or '').strip().lower().rstrip('.').endswith('.onion'):
            raise ValidationError(_l('An onion domain never federates.'))

    def validate_domain(self, field):
        """Normalise to lower case without a trailing dot, then require a plain IDNA-encodable host name."""
        domain = field.data.strip().lower().rstrip('.')
        if not _DOMAIN_CHARS.fullmatch(domain):
            raise ValidationError(_l('Enter a host name such as example.com, with no scheme, port or path.'))
        try:
            domain.encode('idna')
        except UnicodeError:
            raise ValidationError(_l('That is not a valid host name.'))
        if db.session.query(SiteDomain.id).filter_by(domain=domain).first() is not None:
            raise ValidationError(_l('That domain is already listed.'))
        try:
            instance_row_to_take(db.session.connection(), domain)
        except InstanceInUse:
            raise ValidationError(_l('That domain is already a server this site federates with.'))
        field.data = domain


class DomainSettingsForm(FlaskForm):
    """Whether and how a sister domain's members pay. Who may register on it and who may read it are its registration
    mode and private instance, on the Misc form. The route refuses what these may not be set to (plan S25)."""
    paid_membership = BooleanField(_l('Members pay a subscription'),
                                   description=_l('Joining costs a first subscription fee. The registration mode still '
                                                  'applies: closed, nobody new joins, while members go on paying.'))
    referral_codes = BooleanField(_l('Referral codes open this domain'),
                                  description=_l("A valid code from one of this domain's members lets someone sign up "
                                                 "here where signup is not open to the public, or join a paid domain "
                                                 "with what the code gives. Turn it off to refuse every code."))
    registration_offer_id = SelectField(_l('Subscription that registration pays for'), coerce=int, choices=[],
                                        validators=[Optional()], render_kw={'class': 'form-select'})
    lapse_grace_days = IntegerField(_l('Days of access after a subscription ends'), default=7,
                                    validators=[DataRequired(), NumberRange(min=1, max=3650)],
                                    description=_l('After this a member of a paid domain can only renew, export their settings or delete their account. Nothing is deleted.'))
    submit = SubmitField(_l('Save'))


def _web_address(value: str, onion: bool = False) -> str:
    """A bare http or https address, without a trailing slash. Raises ValidationError."""
    parts = urlsplit(value.strip())
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.path.strip('/') or parts.query or parts.fragment:
        raise ValidationError(_l('This must be the address of the server alone, such as https://pay.example.com.'))
    if onion and not parts.hostname.endswith('.onion'):
        raise ValidationError(_l('This must be an .onion address.'))
    return value.strip().rstrip('/')


class BtcpayCredentialsForm(FlaskForm):
    url = StringField(_l('BTCPay Server address'), validators=[Optional(), Length(max=255)],
                      render_kw={'placeholder': 'https://pay.example.com'})
    onion_url = StringField(_l('Its .onion address'), validators=[Optional(), Length(max=255)],
                            description=_l('Without one, BTCPay is not offered on onion domains.'))
    store_id = StringField(_l('Store ID'), validators=[Optional(), Length(max=255)])
    api_key = PasswordField(_l('API key'), validators=[Optional(), Length(max=255)], render_kw={'autocomplete': 'off'})
    webhook_secret = PasswordField(_l('Webhook secret'), validators=[Optional(), Length(max=255)],
                                   render_kw={'autocomplete': 'off'})
    enabled = BooleanField(_l('BTCPay is enabled'), default=True)
    blocked_countries = TextAreaField(_l('Countries refused at checkout'), validators=[Optional(), Length(max=2000)],
                                      render_kw={'rows': 2},
                                      description=_l('Two-letter country codes, separated by spaces or commas. A payer '
                                                     'located in one of them by their address is refused before an '
                                                     'invoice is made; one whose country cannot be told is let through '
                                                     'and logged. Empty turns the screening off. Needs GEOIP_COUNTRY_DB.'))
    save_btcpay = SubmitField(_l('Save'))

    def validate_url(self, field):
        field.data = _web_address(field.data)

    def validate_onion_url(self, field):
        field.data = _web_address(field.data, onion=True)

    def validate_blocked_countries(self, field):
        try:
            field.data = ' '.join(parse_countries(field.data))
        except ValueError as error:
            raise ValidationError(_l('Not a two-letter country code: %(codes)s', codes=str(error)))


class BtcpayOfferForm(FlaskForm):
    title = StringField(_l('Title'), validators=[DataRequired(), Length(max=255)], description=TIER_TITLE)
    amount = DecimalField(_l('Amount'), places=None, validators=[DataRequired(), NumberRange(min=0.01, max=1000000)])
    currency = StringField(_l('Currency'), validators=[DataRequired(), Length(min=3, max=3)], render_kw={'placeholder': 'USD'})
    interval = SelectField(_l('What one payment buys'), render_kw={'class': 'form-select'},
                           choices=select_choices([('', _l('Nothing recurring: a one-off donation')), ('month', _l('A month')),
                                                   ('year', _l('A year'))]),
                           description=_l('It does not renew by itself: the member pays again.'))
    offer_group = StringField(_l('Group'), validators=[DataRequired(), Length(max=50)], default='plans')
    grants_donor = BooleanField(_l('Grants the Donor label'), default=True)
    donor_days = IntegerField(_l('For one-off payments: how many days the label lasts (blank for good)'),
                              validators=[Optional(), NumberRange(min=1, max=36500)])
    position = IntegerField(_l('Position'), validators=[Optional(), NumberRange(min=0, max=100000)], default=0)
    active = BooleanField(_l('Offered to members'), default=True)
    domains = SelectMultipleField(_l('Domains (none means all)'), choices=[], coerce=int, validators=[Optional()])
    save = SubmitField(_l('Save'))


class PaypalCredentialsForm(FlaskForm):
    client_id = PasswordField(_l('PayPal client ID'), validators=[Optional(), Length(max=255)], render_kw={'autocomplete': 'off'})
    client_secret = PasswordField(_l('PayPal client secret'), validators=[Optional(), Length(max=255)], render_kw={'autocomplete': 'off'})
    webhook_id = StringField(_l('Webhook ID'), validators=[Optional(), Length(max=255)])
    sandbox = BooleanField(_l('Use the PayPal sandbox'), description=_l('Test money only. Turn this off to take real payments.'))
    enabled = BooleanField(_l('PayPal is enabled'), default=True)
    save_paypal = SubmitField(_l('Save'))


class PaypalOfferForm(FlaskForm):
    title = StringField(_l('Title'), validators=[DataRequired(), Length(max=255)], description=TIER_TITLE)
    plan_id = StringField(_l('PayPal plan ID, for a subscription'), validators=[Optional(), Length(max=255)],
                          render_kw={'placeholder': 'P-...'},
                          description=_l('Its price and period are read from PayPal. A plan with a trial, a setup fee or added tax cannot be used.'))
    amount = DecimalField(_l('Or an amount, for a one-off donation'), places=None, validators=[Optional(), NumberRange(min=0.01, max=1000000)])
    currency = StringField(_l('Its currency'), validators=[Optional(), Length(min=3, max=3)], render_kw={'placeholder': 'USD'})
    offer_group = StringField(_l('Group'), validators=[DataRequired(), Length(max=50)], default='plans')
    grants_donor = BooleanField(_l('Grants the Donor label'), default=True)
    donor_days = IntegerField(_l('For one-off payments: how many days the label lasts (blank for good)'),
                              validators=[Optional(), NumberRange(min=1, max=36500)])
    position = IntegerField(_l('Position'), validators=[Optional(), NumberRange(min=0, max=100000)], default=0)
    active = BooleanField(_l('Offered to members'), default=True)
    domains = SelectMultipleField(_l('Domains (none means all)'), choices=[], coerce=int, validators=[Optional()])
    save = SubmitField(_l('Save'))



class DeleteCommunityForm(FlaskForm):
    """Deleting a community from the admin list ends in its deletion for good once the grace period is over, so the
    admin types its name and gives a reason, which goes to the modlog. It was one generic "Are you sure?" with no
    record of who did it or why."""
    confirm_name = StringField(_l('Type the community name to confirm'), validators=[DataRequired()],
                               render_kw={'autocomplete': 'off', 'spellcheck': 'false'})
    reason = StringField(_l('Reason'), validators=[DataRequired(), Length(max=400)],
                         description=_l('Recorded in the modlog.'))
    submit = SubmitField(_l('Delete community'), render_kw={'class': 'btn btn-danger'})
class MassBanForm(FlaskForm):
    users_to_ban = TextAreaField(_l('Users'), validators=[DataRequired()],
                                 render_kw={'placeholder': _l('Actor IDs, one per line or separated by a comma or space.'),
                                            'rows': 10})
    reason = StringField(_l('Reason'))
    purge = BooleanField(_l('Delete all content by these accounts'))
    submit = SubmitField(_l('Mass ban'))


class AutoBanForm(FlaskForm):
    instances = TextAreaField(_l('Instances to follow'), validators=[Length(max=1000)], render_kw={'placeholder': _l('Instance domains, one per line')})
    keywords = TextAreaField(_l('Keywords in ban reason which trigger a local ban'), validators=[Length(max=1000)], render_kw={'placeholder': _l('One keyword or phrase per line')})
    submit = SubmitField(_l('Save'))
