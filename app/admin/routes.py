import os
import re
from types import SimpleNamespace
from datetime import timedelta
from time import sleep
from io import BytesIO
import meteorjson as orjson
import shutil

from flask import request, flash, json, url_for, current_app, redirect, g, abort, send_file, make_response, session
from werkzeug.exceptions import HTTPException
from markupsafe import Markup, escape
from flask_login import current_user, login_user
from flask_babel import _, ngettext
from flask_smorest import abort as abort_with_message
from slugify import slugify
from sqlalchemy import text, desc, or_, and_, delete, update, select, func, true
from sqlalchemy.orm import aliased
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from PIL import Image
from urllib.parse import urlparse
from furl import furl
from wtforms import Label
from wtforms.fields.core import UnboundField

from app.extensions import db, celery, cache
from app.cms import cms_nav_links_changed
from app.branding import ends_inside_markup, offsite_references
from app.custom_themes import THEME_PREVIEW, ThemeFileError, ThemeNameError, add_theme_file, check_name, copy_theme, \
    custom_identifier, custom_themes_for, in_use, is_shipped, manages_themes, remove_theme_files, shipped_css, shipped_name, shipped_themes, \
    owned_theme, theme_file_paths, unique_copy_name, uses
from app.theme_code import ThemeCodeError, archive_name, check_template_name, check_template_source, last_failure, \
    app_template_names, read_archive, write_archive
from app.discovery import sync as discovery_sync
from app.visibility import visible_to_clause
from app.local_only import accounts_shown_here_sql, domain_has_owners, empty_microblogs, user_local_only, without_local_only, without_local_only_actors
from app.activitypub.routes import process_inbox_request, process_delete_request, replay_inbox_request, \
    SIGNATURE_FAILURE_MESSAGES, UNVERIFIED_LOG_MESSAGES
from app.activitypub.signature import post_request, default_context, RsaKeys
from app.activitypub.util import cross_origin_delete_delay, find_actor_or_create, hosted_inbox_hosts, \
    LD_SIGNED_LOG_PREFIX
from app.activitypub.objects import extract_domain_and_actor
from app.admin.community_deletion import GRACE_DAYS, deletion_pending, pending_deletions, restore, schedule_deletion
from app.admin.constants import ReportTypes
from app.payments.offers import offers_on
from app.payments.status import FILTERS as SUBSCRIPTION_FILTERS, subscription_filter, subscription_statuses
from app.payments.refunds import paid_plans
from app.admin.forms import ADMIN_SCOPE_ROLE_DEFAULT, MakeDefaultDomainForm, DeleteCommunityForm, FederationForm, SiteMiscForm, SiteProfileForm, EditCommunityForm, EditUserForm, WarnUserForm, IpBlockForm, EmailDomainBlockForm, EmailBlockForm, \
    EditTopicForm, AddUserForm, PreLoadCommunitiesForm, ImportExportBannedListsForm, \
    EditInstanceForm, RemoteInstanceScanForm, MoveCommunityForm, EditBlockedImageForm, AddBlockedImageForm, \
    CmsPageForm, CreateOfflineInstanceForm, InstanceChooserForm, CloseInstanceForm, EmojiForm, TopicImportForm, \
    EmojiFilterForm, ContactInstanceForm, MastodonDirectoryScanForm, SiteDomainForm, CustomThemeForm, CustomizerForm, DomainSettingsForm, \
    ComplimentaryForm, EndRefundedForm, MassBanForm, AutoBanForm
from flask_wtf import FlaskForm
from app.admin.util import ban_list_entries, unsubscribe_from_everything_then_delete, unsubscribe_from_community, \
    topics_for_form, move_community_images_to_here, switch_to_unsilenced, switch_to_silenced, serialize_topic_tree, \
    create_topic_and_children, fetch_mastodon_directory, directory_candidates, remote_instance_software, \
    get_mass_ban_ids, get_auto_ban_instance_ids, email_old_silent_voters_report
from app.auth.util import send_email_verification, random_token
from app.chat.util import send_message
from app.community.util import save_icon_file, save_banner_file, search_for_community, is_bad_name
from app.instance.util import bulk_follow
from app.community.subscribe import do_subscribe
from app.constants import REPORT_STATE_NEW, REPORT_STATE_ESCALATED, REPORT_STATE_RESOLVED, REPORT_STATE_DISCARDED, \
    REPORT_STATUS_FILTERS, \
    POST_STATUS_REVIEWING, SRC_WEB
from app.email import send_registration_approved_email
from app.admin.roles_routes import user_grants_panel
from app.domain_config import default_change, effective, make_default, own_config
from app.admin.scope import SESSION_KEY, creatable_domains, scope_for
from app.admin.dashboard import pending_registrations, work_cards
from app.maintenance_log import maintenance_page_24h
from app.usage_stats import anonymous_usage_24h, users_seen_24h
from app.admin.navigation import admin_sections
from app.admin.settings_form import NO, YES, Setting, load, offer_inheritance, save, sister_form
from app.admin.audit import allowlist_text, blocklist_text, log_settings_changes, row_changes, row_snapshot, \
    settings_snapshot, sync_allowlist, sync_blocklist
from app.admin.tenant import may_edit_branding, tenant_for
from app.roles import grant_role
import app.shared.admin as shared_admin   # a module import: app.shared.admin reaches this package while mid-import
from app.shared import account_state, sign_up_blocks, site_hidden, watched_words
from app.shared.site import delete_emoji, save_emoji
from app.oauth_server import admin_scopes
from app.permissions import domains_for, holds_any_grant, home_domain_id, may_act_on_user, may_ban
from app.federation_urls import object_base
from app.complimentary import complimentary_of
from app.organizer_reward import free_until_by, paying_referrals_by
from app.models import DEFAULT_DOMAIN_VALUES, TENANT_COLUMNS, CanonicalEmailBlock, EmailDomainBlock, IpBan, AllowedInstances, CommunityDeletion, BannedInstances, ActivityPubLog, CronJobLog, utcnow, Site, Community, \
    CommunityMember, \
    User, Instance, File, Report, Topic, UserRegistration, Role, Post, PostReply, Language, Domain, \
    Tag, DefederationSubscription, BlockedImage, CmsPage, Notification, Emoji, user_file, InstanceRole, Conversation, SiteDomain, instance_row_referenced, DomainConfig, Referral, CustomTheme, CustomThemeTemplate
from app.referral import GENERATOR_CHOICES
from app.storefront import clear_domain_cache, home_storefront, current_storefront, primary_domain, default_domain, storefront_url, canonicalise_text, domain_by_id, hosted_instance_ids, instance_id_of, domain_authority, domain_base_url, acting_as_primary, federating_base, is_hosted_uri, registration_mode_of, hidden_instance_ids
from app.onion_media import DEFAULT_CACHE_BYTES
from app.onion_guard import POW_DIFFICULTY_SETTING, pow_difficulty
from app.shared.community import hold_community_text
from app.shared.registration import approve_registration, deny_registration
from app.shared.report import admin_refusal as report_admin_refusal, assign_report, delete_report, ignore_report, \
    may_delete as may_delete_report, reopen_report, resolve_report
from app.shared.tasks import task_selector
from app.shared.upload import process_file_delete
from app.shared.user import ban_user
from app.translation import LibreTranslateAPI
from app.utils import canonical_host, ip_address, render_template, permission_required, permission_held_anywhere, admin_required, set_setting, get_setting, stored_setting, gibberish, markdown_to_html, \
    moderating_communities, joined_communities, finalize_user_setup, theme_choices, human_filesize, blocked_phrases, \
    topic_tree, languages_for_form, menu_topics, ensure_directory_exists, add_to_modlog, get_request, \
    LEMMYVERSE_MAX_BYTES, LEMMYVERSE_MAX_SECONDS, PAGE_MAX_BYTES, \
    download_defeds, instance_banned, login_required, referrer, \
    community_membership, retrieve_image_hash, posts_with_blocked_images, user_access, reported_posts, user_notes, \
    decrement_unread_counts, \
    safe_order_by, get_task_session, patch_db_session, low_value_reposters, moderating_communities_ids, \
    instance_allowed, trusted_instance_ids, forget_emoji, get_site_as_dict, roles_with, sql_file, sanitize_svg, sanitise_posting_warning, inbox_domain
from app.admin import bp
import app.extensions as app_pkg
import time
from app.plugins import get_loaded_plugins, get_plugin_hooks
from app.form_choices import select_choices
from app.tokens.customizer import origin_of
from app.tokens import sets as token_sets
from app.tokens.seed import remove_theme_looks, seed_theme


@cache.memoize(timeout=3600, cache_none=True)
def translation_service_languages(endpoint, api_key):
    # D909: the admin home's LibreTranslate status -- a 3 s timeout, and cached for an hour so a slow or failing
    # endpoint costs at most one wait an hour rather than one per page load
    try:
        return LibreTranslateAPI(endpoint, api_key=api_key).languages(timeout=3)
    except Exception as e:
        current_app.logger.warning(f'LibreTranslate status check failed: {e}')
        return None


@bp.route('/', methods=['GET', 'POST'])
@login_required
def admin_home():
    # Every other route on this blueprint carries @permission_required(...);
    # this one carried nothing but @login_required, so any registered account
    # could read the host's load averages, core count, disk usage, plugin list
    # and overdue cron tasks. The dashboard is for anyone who holds a role
    # (RBAC: 'see admin dashboard' is holding any grant), which is what the
    # navigation asks before showing this page's link (app/templates/base.html).
    if not holds_any_grant(current_user.get_id()):   # 'see admin dashboard' is holding any grant at all
        abort(403)

    load1, load5, load15 = os.getloadavg()
    if current_app.config["NUM_CPU"] and current_app.config["NUM_CPU"] != 0:
        num_cores = current_app.config["NUM_CPU"]
    else:
        num_cores = os.cpu_count()
    path = os.getcwd()
    usage = shutil.disk_usage(path)

    total = usage.total
    used = usage.used
    percent_used = used / total * 100

    storage_used = _('Storage used')
    if percent_used > 95:
        disk_usage = f"<span class='blink red'>{storage_used}: {percent_used:.2f}%</span>"
    else:
        disk_usage = f"{storage_used}: {percent_used:.2f}%"
    
    # Get plugin information
    plugins = get_loaded_plugins()
    plugin_hooks = get_plugin_hooks()

    translation_languages = None
    if current_app.config['TRANSLATE_ENDPOINT']:
        translation_languages = translation_service_languages(current_app.config['TRANSLATE_ENDPOINT'],
                                                              current_app.config['TRANSLATE_KEY'])

    # Check maintenance cron tasks were run recently, show a warning if not
    result = db.session.execute(select(CronJobLog)).scalars().all()
    overdue_tasks = []
    for cron_task in result:
        diff_last_run = utcnow() - cron_task.last_run
        if diff_last_run > cron_task.get_frequency():
            overdue_tasks.append(
                f"{cron_task.name} (expected every {cron_task.frequency}, "
                f"last run at {cron_task.last_run.strftime('%Y-%m-%d %H:%M UTC') if cron_task.last_run else 'never'})")
    if overdue_tasks:
        tasks_str = ", ".join(overdue_tasks)
        flash(_('Some cron tasks have not been run recently: %(tasks)s', tasks=tasks_str), 'warning')  # D910

    # The usage counts are the whole instance's, every domain's: shown only to whoever may change its settings, which
    # no grant limited to some domains can carry, and not counted for anyone else
    usage = None
    if user_access('change instance settings', current_user.get_id()):
        usage = {'users_seen': users_seen_24h(), 'anonymous': anonymous_usage_24h(),
                 'maintenance': maintenance_page_24h(),
                 'maintenance_configured': bool(current_app.config.get('MAINTENANCE_LOG'))}

    return render_template('admin/home.html', title=_('Admin'), load1=load1, load5=load5, load15=load15,
                           num_cores=num_cores, disk_usage=disk_usage,
                           usage=usage,
                           plugins=plugins, plugin_hooks=plugin_hooks,
                           translation_languages=translation_languages, work_cards=work_cards(),
                           sections=admin_sections())


# The logo files an upload makes, as `save_logo_upload` names them. Site keeps the first five on its row and the last two
# in the settings of the same names; a domain keeps all seven on its DomainConfig row.
SITE_LOGO_FIELDS = ('logo', 'logo_180', 'logo_152', 'logo_32', 'logo_16')
LOGO_FIELDS = SITE_LOGO_FIELDS + ('logo_192', 'logo_512')
# The dark-mode logo's files, on Site's row and a domain's alike: the upload and the copy the header shows
DARK_LOGO_FIELDS = ('logo_dark', 'logo_dark_152')
# The sized copies a logo upload makes (Site keeps the last two in settings), and the one a dark logo upload makes
LOGO_SIZES = (('logo_180', 180), ('logo_152', 152), ('logo_32', 32), ('logo_16', 16), ('logo_512', 512),
              ('logo_192', 192))
DARK_LOGO_SIZES = (('logo_152', 152),)
LOGO_MEDIA = 'app/static/media'
# Every name `save_logo_upload` gives a file: logo_, five characters of gibberish, a size suffix or none, an image
# extension in whatever case it was uploaded in
_UPLOADED_LOGO = re.compile(r'/static/media/logo_[0-9A-Za-z]{5}(_(100|180|152|32|16|192|512))?\.(png|jpe?g|webp|svg)',
                            re.IGNORECASE)


def _png_copies(directory: str, base_filename: str, file_ext: str, written: list[str],
                sizes=LOGO_SIZES) -> tuple[dict[str, str], bool]:
    """The PNG copies of the decoded upload `base_filename` + `file_ext` in `directory`: each one's URL path by field,
    and whether the upload itself is then to be removed (it is not when it is one of the copies). Each file's path is
    appended to `written` as soon as it is saved, so a failure part way removes exactly those."""
    # For non-SVG uploads, create PNG thumbnails for PWA compatibility
    logos = {}
    img = Image.open(f'{directory}/{base_filename}{file_ext}')
    if img.width > 100:
        img.thumbnail((100, 100))
        img.save(f'{directory}/{base_filename}_100.png')
        written.append(f'{directory}/{base_filename}_100.png')
        logos['logo'] = f'/static/media/{base_filename}_100.png'
        delete_original = True
    else:
        img.save(f'{directory}/{base_filename}.png')
        written.append(f'{directory}/{base_filename}.png')
        logos['logo'] = f'/static/media/{base_filename}.png'
        # Only when the original is a DIFFERENT file. This arm
        # writes <base>.png, which for a .png upload is the
        # uploaded file itself -- so an unconditional delete here
        # unlinked the logo it had just stored, and a site icon of
        # 100px or less (the common case) became a 404 on every
        # page. A .jpg or .webp source is a different path and is
        # still removed.
        delete_original = (f'{directory}/{base_filename}.png' !=
                           f'{directory}/{base_filename}{file_ext}')

    # Save multiple copies of the logo - different sizes, all as PNG
    # Create 512x512 and 192x192 versions too, which Site keeps in settings
    for field, size in sizes:
        img = Image.open(f'{directory}/{base_filename}{file_ext}')
        img.thumbnail((size, size))
        img.save(f'{directory}/{base_filename}_{size}.png')
        written.append(f'{directory}/{base_filename}_{size}.png')
        logos[field] = f'/static/media/{base_filename}_{size}.png'

    return logos, delete_original


def save_logo_upload(upload, directory: str, sizes=LOGO_SIZES) -> dict[str, str]:
    """Store an uploaded logo in `directory` (the served media directory, app/static/media) and make its sized PNG
    copies. Returns the URL path of each file, by field: the five Site keeps on its row, then `logo_192` and `logo_512`,
    the PWA manifest's icons; with `sizes`, `logo` and those copies only. An SVG is stored as uploaded, once
    sanitized, with no copies: every other field is ''.

    Removes nothing a logo already occupies: the caller does, once the replacement is assigned. An upload this will not
    take (not one of the image types, an SVG that cannot be sanitized, an image Pillow cannot decode or cannot
    write as PNG) is a 400, with
    nothing of it left on disk."""
    allowed_extensions = ['.jpg', '.jpeg', '.png', '.webp', '.svg']  # D918: no GIF site icons
    file_ext = os.path.splitext(upload.filename)[1]
    if file_ext.lower() not in allowed_extensions:
        abort(400)
    ensure_directory_exists(directory)

    # Save logo file, under a base name no file in the directory has: its copies are then its own alone. The original
    # is created exclusively, so an upload that took the same base meanwhile is never overwritten; this one draws again.
    while True:
        base_filename = f'logo_{gibberish(5)}'
        if any(name.startswith((f'{base_filename}.', f'{base_filename}_')) for name in os.listdir(directory)):
            continue
        try:
            with open(f'{directory}/{base_filename}{file_ext}', 'xb') as stored:
                shutil.copyfileobj(upload.stream, stored)
        except FileExistsError:
            continue
        break

    # An SVG that cannot be sanitized is rejected. The '.svg' branch
    # below stores the file as uploaded -- no Pillow re-encode -- and
    # serves it from this site's own origin as the site logo, on every
    # page. sanitize_svg has already destroyed the file by the time it
    # returns False, and abort(400) is what the extension check above
    # does with an upload this route will not accept.
    #
    # The predicate is .lower() because allowed_extensions is checked
    # with .lower() and the form's FileAllowed lowercases too, so '.SVG'
    # reaches here and must be sanitized like any other SVG.
    if file_ext.lower() == '.svg' and not sanitize_svg(f'{directory}/{base_filename}{file_ext}'):
        abort(400)

    # Decode the upload BEFORE anything is destroyed or derived from
    # it. .load() and not .verify(): verify() reads headers only, and a
    # truncated image passes it and then raises inside thumbnail()
    # further down -- past the point where the superseded files have
    # been removed. An upload that cannot be decoded is a 400 with its
    # bytes deleted, which is what the extension check above already
    # does with an upload this route will not accept.
    if file_ext.lower() != '.svg':
        try:
            Image.open(f'{directory}/{base_filename}{file_ext}').load()
        except Exception:
            os.unlink(f'{directory}/{base_filename}{file_ext}')
            abort(400)

    # .lower(), like the sanitize guard above and like every other
    # '.svg' predicate in the repository. Without it a '.SVG' upload --
    # which allowed_extensions and the form's FileAllowed both accept,
    # because both lowercase -- was sanitized as an SVG and then handed
    # to Image.open, raising and leaving the file in the served media
    # root with nothing to remove it.
    if file_ext.lower() == '.svg':
        # For SVG uploads, clear all logo fields and settings
        return {'logo': f'/static/media/{base_filename}{file_ext}', **{field: '' for field, _size in sizes}}

    # A decodable image can still be one Pillow will not write as PNG (a CMYK JPEG): every copy `_png_copies` makes is a PNG. That
    # is a 400 with every file of this upload removed, never a 500 with them left in the media root.
    written = [f'{directory}/{base_filename}{file_ext}']
    try:
        logos, delete_original = _png_copies(directory, base_filename, file_ext, written, sizes)
    except Exception:
        # Exactly the files this upload wrote, never whatever else shares their names' prefix
        for path in dict.fromkeys(written):
            if os.path.isfile(path):
                os.unlink(path)
        # flask_smorest's abort: the app's HTTP error handler sends the message it carries, never a description
        abort_with_message(400, message=_('That image could not be made into PNG icons. Save it as an RGB PNG or '
                                          'JPEG and upload it again.'))

    if delete_original:
        os.unlink(f'{directory}/{base_filename}{file_ext}')
    return logos


def save_dark_logo_upload(upload, directory: str) -> dict[str, str]:
    """Store an uploaded dark-mode logo as `save_logo_upload` stores a logo, with the one copy pages show: by field,
    `logo_dark` (the upload, or its 100 pixel copy) and `logo_dark_152` (what the header shows of a raster upload, ''
    for an SVG)."""
    logos = save_logo_upload(upload, directory, DARK_LOGO_SIZES)
    return {'logo_dark': logos['logo'], 'logo_dark_152': logos['logo_152']}


def save_logo_upload_after(upload, directory: str, earlier: dict[str, str]) -> dict[str, str]:
    """`save_logo_upload`, in a save that has already stored another upload, whose files by field are `earlier`: an
    upload this refuses removes those too, so a refused save leaves nothing of either on disk."""
    try:
        return save_logo_upload(upload, directory)
    except HTTPException:
        for path in earlier.values():
            if path and os.path.isfile(f'app{path}'):
                os.unlink(f'app{path}')
        raise


def _logo_paths_in_use() -> set[str]:
    """The real path of every logo file something names: every domain's configuration row, the default domain's
    included, dark logos and icons included."""
    paths = [getattr(row, field) for row in db.session.query(DomainConfig) for field in LOGO_FIELDS + DARK_LOGO_FIELDS]
    return {os.path.realpath(f'app{path}') for path in paths if path}


def remove_superseded_logos(paths: list[str | None]) -> None:
    """Unlink the files a domain's replaced or cleared logo named, once the row no longer names them. `paths` are
    the row's stored values, never anything a form posted. A file goes only when this domain's own upload wrote it:
    - its name is one `save_logo_upload` gives;
    - it is not a symlink, and with every symlink and `..` resolved it is that same name directly inside the media
      directory;
    - nothing else names it: no domain's configuration row, the default domain's and this one as saved included.
    Anything else is left where it is, and logged. What is unlinked is the path the row names, never a resolved target:
    a symlink named like a logo would otherwise delete whatever it points at."""
    media = os.path.realpath(LOGO_MEDIA)
    in_use = _logo_paths_in_use()
    for path in paths:
        if not path:
            continue
        stored = f'app{path}'
        real = os.path.realpath(stored)
        if not _UPLOADED_LOGO.fullmatch(path) or os.path.islink(stored) or \
                real != os.path.join(media, os.path.basename(path)) or real in in_use:
            current_app.logger.info('branding: %s not removed: not a file this domain\'s logo upload alone wrote', path)
        elif os.path.isfile(stored):
            os.unlink(stored)


def offsite_by_field(own_host: str, css: str = '', sidebar_html: str = '', about_html: str = '',
                     logos: list[str] = (), description: str = '', dark_logos: list[str] = ()) -> dict[str, list[str]]:
    """Each branding form field with an off-site reference (spec §3.4), and its references. The sidebar and About are
    checked as the HTML made from their Markdown: a Markdown image is not HTML, the HTML it becomes loads. The tagline
    is checked as HTML: pages write it as it is stored. CSS is checked as HTML too, for markup that would load were its
    style element ever closed (app/branding.py)."""
    found = {'description': offsite_references(html=description, own_host=own_host),
             'additional_css': offsite_references(css=css, html=css, own_host=own_host),
             'sidebar': offsite_references(html=sidebar_html, own_host=own_host),
             'about': offsite_references(html=about_html, own_host=own_host),
             'logo': offsite_references(urls=logos, own_host=own_host),
             'logo_dark': offsite_references(urls=dark_logos, own_host=own_host)}
    return {field: references for field, references in found.items() if references}


def flash_offsite_warning(found: dict[str, list[str]]) -> None:
    """Advise, off the onion, that a saved branding loads from another site (spec §3.4): nothing is refused."""
    if found:
        references = list(dict.fromkeys(reference for field in found.values() for reference in field))
        flash(_("Saved, but visitors' browsers will load these from another site: %(references)s",
                references=', '.join(references)), 'warning')


def unfinished_fields(texts: dict[str, str], found: dict[str, list[str]]) -> list[str]:
    """The fields of `texts` (form field to the HTML pages write for it) that end inside markup
    (`ends_inside_markup`), other than those `found` already names."""
    return [field for field, text in texts.items() if field not in found and ends_inside_markup(text)]


def flash_unfinished_warning(fields: list[str]) -> None:
    """Advise, off the onion, that a saved field ends inside markup, which takes in the page's markup after it."""
    if fields:
        flash(_('Saved, but these end inside an unfinished tag or other markup, which takes in the rest of the page: '
                '%(fields)s', fields=', '.join(fields)), 'warning')


# The Site page (MT4): one domain's profile and look. `edit domain branding` on a sister domain lets its holder change
# BRANDING_FIELDS and its logos; the rest, and anything on the default domain, take `change instance settings`.
BRANDING_FIELDS = ('name', 'description', 'taglines', 'default_theme', 'additional_css', 'sidebar', 'about')
PROFILE_FIELDS = ('announcement', 'legal_information', 'contact_email', 'tos_url', 'source_url', 'bug_report_url',
                  'get_involved_url', 'join_url')
# Each Markdown source is stored with the HTML made from it, never one without the other
MARKDOWN_FIELDS = ('sidebar', 'about', 'announcement', 'legal_information')


# The modern UI's domain settings (modern UI spec §11, MU23): select fields, each checked against its own options by
# ui_setting_values. What the default domain's row holds when nothing valid was posted or stored (MT3).
UI_SETTINGS = {'default_ui': 'classic', 'offer_modern_ui': False, 'show_scores': 'always'}


def ui_setting_choices(is_default: bool) -> dict[str, list]:
    """Each modern UI setting's options: a sister domain may also leave each to the default domain ('')."""
    inherit = [] if is_default else [('', _("The default domain's"))]
    return {'default_ui': inherit + [('classic', _('Classic')), ('modern', _('Modern'))],
            'offer_modern_ui': inherit + [('no', _('No')), ('yes', _('Yes'))],
            'show_scores': inherit + [('always', _('Always')), ('after_vote', _('After the member votes'))]}


def ui_setting_form_value(field: str, stored) -> str:
    """What a setting's select shows for the row `stored`: '' for inherited, and 'yes' or 'no' for the one boolean."""
    value = getattr(stored, field, None)
    if field == 'offer_modern_ui' and value is not None:
        return 'yes' if value else 'no'
    return value or ''


def ui_setting_values(stored, is_default: bool) -> dict:
    """The modern UI settings as the form posted them. A value not on offer, or none posted, keeps what is stored; a
    sister's '' is None, the default domain's value; the default domain's row never holds None."""
    values = {}
    for field, options in ui_setting_choices(is_default).items():
        posted = request.form.get(field)
        if posted in {value for value, _label in options}:
            value = None if posted == '' else (posted == 'yes' if field == 'offer_modern_ui' else posted)
        else:
            value = getattr(stored, field, None)
        if is_default and value is None:
            value = UI_SETTINGS[field]
        values[field] = value
    return values


def _markdown_html(field: str, text: str) -> str:
    if not text:
        return ''
    if field == 'announcement':
        return markdown_to_html(text, anchors_new_tab=False, a_target="")
    return markdown_to_html(text, a_target="")


@bp.route('/site', methods=['GET', 'POST'])
@login_required
def admin_site():
    """The picked domain's profile and look (spec 2026-11-20-multitenant-domain-config MT4). A sister domain's blank
    field is the default domain's. An onion's page may load nothing from another site, so a save that would is refused
    there (branding spec §3.4); elsewhere it is saved with a warning."""
    tenant = tenant_for(may_edit_branding)
    if tenant is None:
        return redirect(url_for('auth.permission_denied'))
    domain = tenant.domain
    whole = user_access('change instance settings', current_user.get_id())
    editable = BRANDING_FIELDS + (PROFILE_FIELDS if whole else ())
    stored = tenant.stored()
    form = SiteProfileForm()
    stored_theme = getattr(stored, 'default_theme', None) or ''
    themes = ([] if tenant.is_default else [('', _("The default domain's"))]) + theme_choices(domain.id, stored_theme)
    form.default_theme.choices = select_choices(themes)
    for field, options in ui_setting_choices(tenant.is_default).items():
        getattr(form, field).choices = options
    if form.validate_on_submit():
        before = settings_snapshot()   # before any value reaches a row: the snapshot reads the same objects
        # A field the post leaves out is blank, as an emptied one is: on a sister domain it is the default domain's
        values = {field: canonicalise_text(getattr(form, field).data or '') if field in MARKDOWN_FIELDS
                  else (getattr(form, field).data or '') for field in editable}
        if 'default_theme' not in request.form or values['default_theme'] not in {value for value, _label in themes}:
            values['default_theme'] = stored_theme   # a post without the select, or with a theme not on offer
        html = {field: _markdown_html(field, values[field]) for field in MARKDOWN_FIELDS if field in values}
        upload = request.files.get('logo')
        uploading = bool(upload and upload.filename)
        replacing = uploading or form.remove_logo.data
        # The logo the row keeps when it is not replaced. A new upload is this site's own media: never off-site.
        kept_logos = [] if replacing or stored is None else [getattr(stored, field) or '' for field in LOGO_FIELDS]
        upload_dark = request.files.get('logo_dark')
        uploading_dark = bool(upload_dark and upload_dark.filename)
        replacing_dark = uploading_dark or form.remove_logo_dark.data
        kept_dark = [] if replacing_dark or stored is None else \
            [getattr(stored, field) or '' for field in DARK_LOGO_FIELDS]
        found = offsite_by_field(domain.domain, values['additional_css'], html['sidebar'], html['about'], kept_logos,
                                 values['description'], kept_dark)
        # A field that ends inside markup is finished by whatever the page writes after it, which nothing here can
        # check: the onion's pages would drop it (app/branding.py), so the onion refuses it; elsewhere it is advised.
        # The CSS is read as HTML on the onion only, as its pages read it.
        texts = {'description': values['description'], 'sidebar': html['sidebar'], 'about': html['about']}
        if domain.is_onion:
            texts['additional_css'] = values['additional_css']
        unfinished = unfinished_fields(texts, found)
        if tenant.is_default and not values['contact_email']:   # the default domain's page takes the whole permission
            form.contact_email.errors.append(_('The default domain needs a contact address.'))
        elif (found or unfinished) and domain.is_onion:
            # The onion never loads anything off the onion (spec §3.4): refused, and nothing written
            for field, references in found.items():
                getattr(form, field).errors.append(_('Off the onion: %(references)s', references=', '.join(references)))
            for field in unfinished:
                getattr(form, field).errors.append(_('This ends inside an unfinished tag or other markup, which the '
                                                     'onion cannot check. Finish or remove it.'))
        else:
            dark_logos = save_dark_logo_upload(upload_dark, LOGO_MEDIA) if uploading_dark else \
                dict.fromkeys(DARK_LOGO_FIELDS, '')
            logos = save_logo_upload_after(upload, LOGO_MEDIA, dark_logos) if uploading else \
                dict.fromkeys(LOGO_FIELDS, '')
            target = tenant.target()
            superseded = []
            if replacing:
                superseded = [getattr(target, field) for field in LOGO_FIELDS]
                for field in LOGO_FIELDS:
                    setattr(target, field, logos[field])
            if replacing_dark:
                superseded += [getattr(target, field) for field in DARK_LOGO_FIELDS]
                for field in DARK_LOGO_FIELDS:
                    setattr(target, field, dark_logos[field])
            for field, value in values.items():
                setattr(target, field, value)
            for field, value in ui_setting_values(stored, tenant.is_default).items():
                setattr(target, field, value)
            for field, value in html.items():
                setattr(target, f'{field}_html', value)
            site = db.session.get(Site, 1)
            if site is None:   # an install that never made one: the instance-wide row every request reads
                site = Site()
                db.session.add(site)
            site.updated = utcnow()
            db.session.commit()   # the commit clears each domain's memoised configuration (app.domain_config)
            cache.delete_memoized(get_site_as_dict)
            log_settings_changes(current_user, _('Site profile'), f'admin/site?domain={tenant.id}', before, domain.id)
            remove_superseded_logos(superseded)
            flash(_('Settings saved.'))
            flash_offsite_warning(found)
            flash_unfinished_warning(unfinished)
            return redirect(url_for('admin.admin_site', domain=tenant.id))   # the domain just saved, shown
    elif request.method == 'GET' and stored is not None:
        for field in BRANDING_FIELDS + PROFILE_FIELDS:
            getattr(form, field).data = getattr(stored, field) or ''
        for field in UI_SETTINGS:
            getattr(form, field).data = ui_setting_form_value(field, stored)
    return render_template('admin/site.html', title=_('Site profile'), form=form, tenant=tenant, stored=stored,
                           editable=set(editable) | set(UI_SETTINGS), inherited=tenant.inherited(),
                           roles_with=roles_with('change instance settings'))


@bp.route('/domains', methods=['GET', 'POST'])
@login_required
def admin_domains():
    """Every domain, and the form to add one, for `manage domains`. A holder of `edit domain branding` alone sees the
    domains they hold it on, with branding links only (spec, What scoped holders see)."""
    can_manage = user_access('manage domains', current_user.get_id())
    scope = scope_for('edit domain branding')
    if not can_manage and not scope.held:
        return redirect(url_for('auth.permission_denied'))
    form = SiteDomainForm()
    if request.method == 'POST' and not can_manage:
        return redirect(url_for('auth.permission_denied'))
    if form.validate_on_submit():
        # The default row is locked to SERVER_NAME (spec §3.1). Nothing the form posts can set it. An install
        # that never ran the seed has no rows, and adding the first would unregister SERVER_NAME, so seed it.
        if db.session.query(SiteDomain.id).first() is None:
            implicit = primary_domain()
            db.session.add(SiteDomain(domain=implicit.domain, scheme=implicit.scheme, federates=True, is_primary=True))
        scheme = 'http' if form.domain.data.endswith('.onion') else form.scheme.data
        # Who may register is the default domain's mode unless it is closed
        db.session.add(SiteDomain(domain=form.domain.data, scheme=scheme, federates=form.federates.data,
                                  registration_mode=form.registration_mode.data or None, is_primary=False))
        db.session.commit()
        clear_domain_cache()
        flash(_('Domain added.'))
        return redirect(url_for('admin.admin_domains'))
    rows = db.session.query(SiteDomain).filter(true() if can_manage else scope.clause(SiteDomain.id)) \
        .order_by(SiteDomain.id).all()
    implicit_primary = primary_domain() if not rows and can_manage else None
    shown = rows + ([implicit_primary] if implicit_primary else [])
    return render_template('admin/domains.html', title=_('Domains'), form=form, rows=rows, can_manage=can_manage,
                           implicit_primary=implicit_primary, default_id=default_domain().id,
                           may_choose_default=can_manage and user_access('change instance settings', current_user.get_id()),
                           registration_modes={row.id: registration_mode_of(row) for row in shown},
                           theme_rows={row.id for row in rows if may_manage_themes(row)})


@bp.route('/domains/<int:domain_id>/default', methods=['GET', 'POST'])
@login_required
@permission_required('manage domains')
def admin_domains_default(domain_id):
    """Make a domain the default domain, whose settings every other domain's blank ones are (spec
    2026-12-05-default-domain-design.md, DD4): the page says what that changes, and its button does it. It changes
    every domain's inherited settings, so it takes `change instance settings` as well as `manage domains`."""
    if not user_access('change instance settings', current_user.get_id()):
        return redirect(url_for('auth.permission_denied'))
    row = db.session.get(SiteDomain, domain_id) or abort(404)
    change = default_change(row)
    form = MakeDefaultDomainForm()
    if form.validate_on_submit():
        if change.refusal is not None:
            flash(change.refusal, 'error')
            return redirect(url_for('admin.admin_domains'))
        before = settings_snapshot()
        make_default(row)
        db.session.commit()   # which clears every domain's memoised configuration (app.domain_config)
        cache.delete_memoized(get_site_as_dict)
        log_settings_changes(current_user, _('Domains'), 'admin/domains', before)
        flash(_('%(domain)s is the default domain now.', domain=row.domain))
        return redirect(url_for('admin.admin_domains'))
    return render_template('admin/domain_default.html', title=_('Make %(domain)s the default domain', domain=row.domain),
                           form=form, change=change, labels=setting_labels(), primary=primary_domain().domain)


def setting_labels() -> dict[str, str]:
    """Each configuration column as the settings pages name it (its form field's label), else its own name."""
    labels = {}
    pages = ((SiteProfileForm, [Setting(name) for name in TENANT_COLUMNS]), (SiteMiscForm, MISC_SETTINGS + JOINING_SETTINGS),
             (InstanceChooserForm, CHOOSER_SETTINGS))
    for form_class, settings in pages:
        for setting in settings:
            field = getattr(form_class, setting.field, None)
            if isinstance(field, UnboundField) and setting.name in TENANT_COLUMNS:
                labels.setdefault(setting.name, str(field.args[0] if field.args else field.kwargs.get('label', setting.name)))
    return {name: labels.get(name, name.replace('_', ' ').capitalize()) for name in TENANT_COLUMNS}


def _drop_empty_microblogs(site_domain_id: int) -> bool:
    """Delete the domain's own microblogs community while nothing was posted in it (spec
    2026-12-09-per-domain-microblogs-design.md): the site made it, so it does not keep the domain. True when a row
    still refers to it (a member, a block), and it is kept."""
    try:
        with db.session.begin_nested():
            for community in empty_microblogs(site_domain_id):
                db.session.delete(community)
    except IntegrityError:
        return True
    return False


@bp.route('/domains/<int:domain_id>/delete', methods=['POST'])
@login_required
@permission_required('manage domains')
def admin_domains_delete(domain_id):
    row = db.session.get(SiteDomain, domain_id) or abort(404)
    if row.is_primary:
        flash(_('The primary domain cannot be deleted.'), 'error')
    elif row.is_default:
        flash(_('The default domain cannot be deleted: make another domain the default first.'), 'error')
    elif domain_has_owners(row.id):
        flash(_('A domain with accounts or communities cannot be deleted.'), 'error')
    elif _drop_empty_microblogs(row.id) or instance_row_referenced(db.session.connection(), row.instance_id):
        # Its instance row would stay behind, no longer a hosted domain's: a peer, listed and polled by its name.
        db.session.rollback()   # and its microblogs community stays
        flash(_('This domain still has content, blocks or other records on its instance row, so it cannot be '
                'deleted.'), 'error')
    else:
        instance_id = row.instance_id
        # Its branding row goes with it: the files its logo upload wrote go once nothing names them
        branding = own_config(row.id)
        logos = [getattr(branding, field) for field in LOGO_FIELDS + DARK_LOGO_FIELDS] if branding is not None else []
        themes = custom_themes_for(row.id, include_retired=True)   # its themes go with it, and their modern looks
        theme_files = theme_file_paths(themes)
        remove_theme_looks([theme.id for theme in themes])
        db.session.delete(row)
        db.session.flush()
        db.session.query(Instance).filter(Instance.id == instance_id).delete(synchronize_session='fetch')
        db.session.commit()
        clear_domain_cache()
        remove_superseded_logos(logos)
        remove_theme_files(theme_files)
        flash(_('Domain deleted.'))
    return redirect(url_for('admin.admin_domains'))


@bp.route('/domains/<int:domain_id>/settings', methods=['GET', 'POST'])
@login_required
def admin_domain_settings(domain_id):
    """Who may join a sister domain, and who may read it, are on its Misc page (MT4)."""
    row = db.session.get(SiteDomain, domain_id) or abort(404)
    return redirect(url_for('admin.admin_misc', domain=row.id))


def domain_settings_refusal(row: SiteDomain, form: DomainSettingsForm, usable_offers: set, may_choose_offer: bool) -> str | None:
    """Why a domain can't be set to what `form` says, or None (plan S5, S6, S8, S24). Its private instance may be the
    default domain's (MT7), which counts as what it would then be."""
    now = effective(row)['private_instance']
    private = {YES: True, NO: False}.get(form.private_instance.data, effective(default_domain())['private_instance'])
    if private and not now and row.federates:
        return _('A domain that federates cannot require login: what it has federated has already left this server.')
    if form.registration_offer_id.data != (row.registration_offer_id or 0) and not may_choose_offer:
        return _('Choosing what registration pays for needs the manage monetization permission.')
    if form.paid_membership.data and form.registration_offer_id.data not in usable_offers:
        return _('A paid domain needs a subscription that is on offer on that domain. On an onion domain that means one from '
                 'BTCPay Server with an .onion address of its own.')
    return None


def may_manage_themes(row: SiteDomain) -> bool:
    """Whether the current user manages domain `row`'s custom themes (custom themes spec CT4)."""
    return manages_themes(current_user.get_id(), row)


def _themes_domain(domain_id: int) -> SiteDomain:
    """The domain whose themes a request is about; 404 when there is none, 403 unless the user manages its themes."""
    row = db.session.get(SiteDomain, domain_id) or abort(404)
    if not may_manage_themes(row):
        abort(403)
    return row


def _domain_theme(row: SiteDomain, theme_id: int) -> CustomTheme:
    """Domain `row`'s custom theme `theme_id`; 404 for one it does not own, so another domain's is never reached."""
    theme = db.session.get(CustomTheme, theme_id)
    if theme is None or theme.site_domain_id != row.id:
        abort(404)
    return theme


def _log_theme(action: str, row: SiteDomain, name: str, reason: str = '') -> None:
    # relative, as every modlog link is: the modlog writes '/' + link, and '//admin/…' would name another host
    add_to_modlog(action, actor=current_user, reason=reason, link_text=name,
                  link=url_for('admin.admin_domain_themes', domain_id=row.id).lstrip('/'), site_domain_id=row.id)


def _describe_uses(found: dict) -> str:
    parts = []
    if found['domain_default']:
        parts.append(_('the domain\'s default theme'))
    if found['users']:
        parts.append(ngettext('%(num)d person\'s own theme', '%(num)d people\'s own theme', found['users']))
    if found['communities']:
        parts.append(ngettext('%(num)d community\'s theme', '%(num)d communities\' theme', found['communities']))
    return ', '.join(parts)


def may_manage_any_themes(domain) -> bool:
    """Whether the current user manages `domain`'s custom themes, a domain with a row (CT4)."""
    return domain.id is not None and may_manage_themes(domain)


@bp.route('/themes', methods=['GET'])
@login_required
def admin_themes():
    """The picked domain's themes (MT4)."""
    tenant = tenant_for(may_manage_any_themes)
    if tenant is None:
        return redirect(url_for('auth.permission_denied'))
    return redirect(url_for('admin.admin_domain_themes', domain_id=tenant.domain.id))


@bp.route('/domains/<int:domain_id>/themes', methods=['GET'])
@login_required
def admin_domain_themes(domain_id):
    """A domain's themes (custom themes spec §3.5): the shipped ones, to view and copy, and its own. The picker here
    opens another domain's (/admin/themes)."""
    row = _themes_domain(domain_id)
    form = CustomizerForm(data={'customizer_url': get_setting('customizer_url', '')}) if _may_set_customizer() else None
    return _domain_themes_page(row, form)


def _may_set_customizer() -> bool:
    """Whether the current user changes the instance-wide theme customizer address (modern UI P6): `change instance
    settings` holders only, as on the Misc page where it was before, since it decides who may frame a preview."""
    return user_access('change instance settings', current_user.get_id())


def _domain_themes_page(row: SiteDomain, customizer_form):
    session[SESSION_KEY] = row.id   # the page is this domain's: the picker says so, and the other pages follow
    tenant_for(may_manage_any_themes)
    shipped = [(name, shipped_name(name)) for name in shipped_themes()]
    custom = [(theme, uses(theme)) for theme in custom_themes_for(row.id, include_retired=True)]
    return render_template('admin/domain_themes.html', title=_('Themes: %(domain)s', domain=row.domain), row=row,
                           shipped=shipped, custom=custom, describe_uses=_describe_uses,
                           on_this_domain=current_storefront().id == row.id, customizer_form=customizer_form)


@bp.route('/domains/<int:domain_id>/themes/customizer', methods=['POST'])
@login_required
def admin_domain_themes_customizer(domain_id):
    """Save the theme customizer's address from a domain's Themes page. It is instance-wide: the same on every
    domain's page, and stored as the bare origin. A refused address shows the page again with the error."""
    row = _themes_domain(domain_id)
    if not _may_set_customizer():
        abort(403)
    form = CustomizerForm()
    if not form.validate_on_submit():
        return _domain_themes_page(row, form)
    before = settings_snapshot()
    set_setting('customizer_url', origin_of(form.customizer_url.data) or '')   # kept as the bare origin
    log_settings_changes(current_user, _('Themes'), f'admin/domains/{row.id}/themes', before, row.id)
    flash(_('Settings saved.'))
    return redirect(url_for('admin.admin_domain_themes', domain_id=row.id))


@bp.route('/domains/<int:domain_id>/themes/import', methods=['POST'])
@login_required
def admin_domain_theme_import(domain_id):
    """A new custom theme of this domain from an exported archive (theme code spec §3.5). All or nothing: every check
    runs first, and a refusal is a 400 naming the entry and the reason. Code needs `manage theme code` here."""
    row = _themes_domain(domain_id)
    upload = request.files.get('archive')
    if upload is None or not upload.filename:
        abort(400)
    limit = current_app.config['CUSTOM_THEME_MAX_ARCHIVE_BYTES']
    data = upload.stream.read(limit + 1)
    try:
        if len(data) > limit:
            raise ThemeCodeError(_('The archive is too big (at most %(size)s).', size=human_filesize(limit)))
        found = read_archive(data)
        if found.has_code and not may_change_theme_code(row):
            abort(403)
        if found.base_theme != 'piefed' and not is_shipped(found.base_theme):
            raise ThemeCodeError(_('The theme needs base theme %(base)s, which this site does not have.',
                                   base=found.base_theme))
        offsite = offsite_references(css=found.css, own_host=row.domain)
        if offsite and row.is_onion:
            raise ThemeCodeError(_('styles.css: off the onion: %(references)s', references=', '.join(offsite)))
        limits = theme_file_limits()
        if len(found.files) > limits['files'] or sum(len(d) for d in found.files.values()) > limits['theme_bytes']:
            raise ThemeCodeError(_('files/: more than a theme may hold.'))
    except ThemeCodeError as error:
        flash(_('The theme was not imported: %(why)s', why=str(error)), 'error')
        return admin_domain_themes(domain_id), 400
    try:
        name = check_name(found.name, row.id)
    except ThemeNameError:
        name = unique_copy_name(found.name, row.id)
    theme = CustomTheme(site_domain_id=row.id, name=name, base_theme=found.base_theme, css=found.css,
                        script=found.script, updated_by=current_user.id)
    db.session.add(theme)
    db.session.flush()
    db.session.add_all([CustomThemeTemplate(custom_theme_id=theme.id, name=template, source=source,
                                            updated_at=utcnow()) for template, source in found.templates.items()])
    db.session.commit()
    for filename, content in found.files.items():   # checked above: none of these can be refused
        add_theme_file(theme, filename, content, False, limits)
    seed_theme(theme, data=found.tokens)
    _log_theme('import_theme', row, theme.name,
               reason=upload.filename + (_(', with code') if found.has_code else ''))
    flash(_('Imported %(name)s.', name=theme.name))
    if offsite:
        flash_offsite_warning({'css': offsite})
    return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))


@bp.route('/domains/<int:domain_id>/themes/shipped/<name>', methods=['GET'])
@login_required
def admin_domain_shipped_theme(domain_id, name):
    """A shipped theme's CSS, read-only (CT1)."""
    row = _themes_domain(domain_id)
    if name != 'piefed' and not is_shipped(name):
        abort(404)
    return render_template('admin/domain_theme_view.html', title=shipped_name(name), row=row, name=name,
                           display_name=shipped_name(name), css=shipped_css(name))


@bp.route('/domains/<int:domain_id>/themes/copy', methods=['POST'])
@login_required
def admin_domain_theme_copy(domain_id):
    """Copy a shipped theme, or one of this domain's own, into a new custom theme of this domain."""
    row = _themes_domain(domain_id)
    try:
        source = request.form.get('source', '')
        theme = copy_theme(source, row.id, current_user.id)
    except ValueError:
        abort(400)
    seed_theme(theme, source=owned_theme(source, row.id))   # its modern look (custom theme tokens spec §3.1)
    _log_theme('create_theme', row, theme.name)
    flash(_('Theme "%(name)s" created.', name=theme.name))
    return redirect(url_for('admin.admin_domain_themes', domain_id=row.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/edit', methods=['GET', 'POST'])
@login_required
def admin_domain_theme_edit(domain_id, theme_id):
    """A custom theme's CSS (spec §3.2, §3.8). Over the size cap is a form error. An off-site reference is refused on
    the onion and advised elsewhere, as branding's are."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    form = CustomThemeForm()
    if form.validate_on_submit():
        css = (form.css.data or '').replace('\r\n', '\n')
        limit = current_app.config['CUSTOM_THEME_MAX_CSS_BYTES']
        offsite = offsite_references(css=css, own_host=row.domain)
        if len(css.encode('utf-8')) > limit:
            form.css.errors.append(_('The CSS is over %(size)s.', size=human_filesize(limit)))
        elif offsite and row.is_onion:
            form.css.errors.append(_('Off the onion: %(references)s', references=', '.join(offsite)))
        else:
            theme.css, theme.updated_at, theme.updated_by = css, utcnow(), current_user.id
            db.session.commit()
            _log_theme('edit_theme', row, theme.name)
            flash(_('Theme saved.'))
            flash_offsite_warning({'css': offsite} if offsite else {})
            return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))
    elif request.method == 'GET':
        form.css.data = theme.css
    # not `theme`: that is the Jinja global the page's layout calls
    return render_template('admin/domain_theme_edit.html', title=_('Theme: %(name)s', name=theme.name), row=row,
                           custom_theme=theme, form=form,
                           file_limit=human_filesize(current_app.config['CUSTOM_THEME_MAX_FILE_BYTES']),
                           may_code=may_change_theme_code(row), failure=last_failure(theme.id))


def may_change_theme_code(row: SiteDomain) -> bool:
    """Whether the current user may change theme code on domain `row` (theme code spec §3.1): one of its theme holders
    (checked by `_themes_domain`) who also holds `manage theme code` there."""
    return user_access('manage theme code', current_user.get_id(), on=row)


def _code_theme(domain_id: int, theme_id: int) -> tuple[SiteDomain, CustomTheme]:
    """The domain and theme a theme code request is about: 404 or 403 as `_themes_domain`, and 403 without
    `manage theme code` on that domain."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    if not may_change_theme_code(row):
        abort(403)
    return row, theme


def _code_changed(theme: CustomTheme, action: str, row: SiteDomain, reason: str = ''):
    """After a theme code change: a new version (so no worker serves the old code), no recorded failure, a mod log
    entry, and back to the theme's page."""
    theme.updated_at, theme.updated_by = utcnow(), current_user.id
    theme.code_failed_template = theme.code_failure = theme.code_failed_at = None
    db.session.commit()
    _log_theme(action, row, theme.name, reason=reason)
    return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/export', methods=['POST'])
@login_required
def admin_domain_theme_export(domain_id, theme_id):
    """A custom theme as one zip, code included (theme code spec §3.4). Any theme holder may; it changes nothing."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    look = token_sets.row_of('theme', theme.id)
    data, missing = write_archive(theme, look.published if look is not None else None)
    if missing:
        flash(_('These files of %(theme)s could not be read and were left out of the export: %(files)s',
                theme=theme.name, files=', '.join(missing)), 'warning')
    return send_file(BytesIO(data), mimetype='application/zip', as_attachment=True,
                     download_name=archive_name(theme.name))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/template', methods=['GET'])
@login_required
def admin_domain_theme_template(domain_id, theme_id):
    """The form to add one of a theme's template overrides, or (`?name=`) to change one (theme code spec §3.6)."""
    row, theme = _code_theme(domain_id, theme_id)
    name = request.args.get('name', '')
    found = next((t for t in theme.templates if t.name == name), None)
    return render_template('admin/domain_theme_template.html', title=_('Theme: %(name)s', name=theme.name),
                           row=row, custom_theme=theme, name=name, source=found.source if found else '',
                           names=sorted(app_template_names()))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/template', methods=['POST'])
@login_required
def admin_domain_theme_template_save(domain_id, theme_id):
    """Add or replace one of a theme's template overrides. A name or source that cannot be used is flashed back, as a
    file that cannot be added is."""
    row, theme = _code_theme(domain_id, theme_id)
    name, source = request.form.get('name'), request.form.get('source')
    if name is None or source is None:
        abort(400)
    source = source.replace('\r\n', '\n')
    existing = next((t for t in theme.templates if t.name == name), None)
    try:
        check_template_name(name)
        check_template_source(source)
        if existing is None and len(theme.templates) >= current_app.config['CUSTOM_THEME_MAX_TEMPLATES']:
            raise ThemeCodeError(_('A theme may override at most %(num)d templates.',
                                   num=current_app.config['CUSTOM_THEME_MAX_TEMPLATES']))
    except ThemeCodeError as error:
        flash(_('The template was not saved: %(why)s', why=str(error)), 'error')
        return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))
    if existing is None:
        db.session.add(CustomThemeTemplate(custom_theme_id=theme.id, name=name, source=source, updated_at=utcnow()))
    else:
        existing.source, existing.updated_at = source, utcnow()
    flash(_('Saved the override of %(name)s.', name=name))
    return _code_changed(theme, 'edit_theme_template', row, reason=name)


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/template/remove', methods=['POST'])
@login_required
def admin_domain_theme_template_remove(domain_id, theme_id):
    row, theme = _code_theme(domain_id, theme_id)
    name = request.form.get('name')
    if name is None:
        abort(400)
    found = next((t for t in theme.templates if t.name == name), None) or abort(404)
    db.session.delete(found)
    flash(_('Removed the override of %(name)s.', name=name))
    return _code_changed(theme, 'remove_theme_template', row, reason=name)


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/script', methods=['POST'])
@login_required
def admin_domain_theme_script(domain_id, theme_id):
    """Set a theme's own scripts.js (theme code spec §3.6); it replaces its base theme's."""
    row, theme = _code_theme(domain_id, theme_id)
    script = (request.form.get('script') or '').replace('\r\n', '\n')
    if not script:
        abort(400)
    limit = current_app.config['CUSTOM_THEME_MAX_SCRIPT_BYTES']
    if len(script.encode('utf-8')) > limit:
        flash(_('The script is over %(size)s.', size=human_filesize(limit)), 'error')
    elif '\x00' in script:
        flash(_('The script may not contain a NUL character.'), 'error')
    else:
        theme.script = script
        flash(_('Script saved.'))
        return _code_changed(theme, 'edit_theme_script', row)
    return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/script/remove', methods=['POST'])
@login_required
def admin_domain_theme_script_remove(domain_id, theme_id):
    row, theme = _code_theme(domain_id, theme_id)
    if not theme.script:
        abort(404)
    theme.script = None
    flash(_('Removed the script: the theme uses %(base)s\'s again.', base=theme.base_theme))
    return _code_changed(theme, 'remove_theme_script', row)


def theme_file_limits() -> dict:
    config = current_app.config
    return {'file_bytes': config['CUSTOM_THEME_MAX_FILE_BYTES'], 'theme_bytes': config['CUSTOM_THEME_MAX_BYTES'],
            'files': config['CUSTOM_THEME_MAX_FILES']}


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/files', methods=['POST'])
@login_required
def admin_domain_theme_upload(domain_id, theme_id):
    """Add an image or font to a theme, or replace one of the same name (spec §3.7)."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    upload = request.files.get('file')
    if upload is None or not upload.filename:
        abort(400)
    limit = current_app.config['CUSTOM_THEME_MAX_FILE_BYTES']
    data = upload.stream.read(limit + 1)   # one byte over is enough to know it is too big
    try:
        added = add_theme_file(theme, upload.filename, data, bool(request.form.get('replace')), theme_file_limits())
    except ThemeFileError as error:
        flash(_('The file was not added: %(why)s', why=str(error)), 'error')
    else:
        theme.updated_by = current_user.id
        db.session.commit()
        _log_theme('add_theme_file', row, theme.name, reason=added.filename)
        flash(_('Added %(name)s. Use it in the CSS as url(files/%(name)s).', name=added.filename))
    return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/files/<int:file_id>/delete', methods=['POST'])
@login_required
def admin_domain_theme_file_delete(domain_id, theme_id, file_id):
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    file = next((file for file in theme.files if file.id == file_id), None) or abort(404)
    filename, path = file.filename, file.path
    db.session.delete(file)
    theme.updated_at, theme.updated_by = utcnow(), current_user.id
    db.session.commit()
    remove_theme_files([path])
    _log_theme('remove_theme_file', row, theme.name, reason=filename)
    flash(_('Removed %(name)s.', name=filename))
    return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/preview', methods=['POST'])
@login_required
def admin_domain_theme_preview(domain_id, theme_id):
    """Show this domain's pages in a theme for the theme holder alone, changing no default (spec §3.5). The session
    is per host, so it is started from the domain itself."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    if current_storefront().id != row.id:
        abort(400)
    session[THEME_PREVIEW] = {'domain_id': row.id, 'theme': custom_identifier(theme.id)}
    return redirect('/')


@bp.route('/theme-preview/stop', methods=['POST'])
@login_required
def admin_theme_preview_stop():
    session.pop(THEME_PREVIEW, None)
    return redirect(referrer('/'))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/rename', methods=['POST'])
@login_required
def admin_domain_theme_rename(domain_id, theme_id):
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    try:
        name = check_name(request.form.get('name', ''), row.id, theme.id)
    except ThemeNameError as error:
        flash(_('The theme was not renamed: %(why)s', why=str(error)), 'error')
    else:
        old, theme.name, theme.updated_by = theme.name, name, current_user.id
        db.session.commit()
        _log_theme('rename_theme', row, name, reason=old)
        flash(_('Theme renamed.'))
    return redirect(url_for('admin.admin_domain_themes', domain_id=row.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/<any(retire, unretire):change>', methods=['POST'])
@login_required
def admin_domain_theme_retire(domain_id, theme_id, change):
    """Retire a theme (offered in no picker, still shown where chosen: CT9), or offer it again."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    theme.retired, theme.updated_by = change == 'retire', current_user.id
    db.session.commit()
    _log_theme(f'{change}_theme', row, theme.name)
    flash(_('Theme retired.') if theme.retired else _('Theme offered again.'))
    return redirect(url_for('admin.admin_domain_themes', domain_id=row.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/delete', methods=['POST'])
@login_required
def admin_domain_theme_delete(domain_id, theme_id):
    """Delete a theme nobody uses (CT7). One in use stays, and the message says where it is used."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    if in_use(theme):
        flash(_('"%(name)s" is in use as %(uses)s, so it was not deleted. Retire it to stop offering it.',
                name=theme.name, uses=_describe_uses(uses(theme))), 'error')
    else:
        name, paths = theme.name, theme_file_paths([theme])
        remove_theme_looks([theme.id])
        db.session.delete(theme)
        db.session.commit()
        remove_theme_files(paths)
        _log_theme('delete_theme', row, name)
        flash(_('Theme deleted.'))
    return redirect(url_for('admin.admin_domain_themes', domain_id=row.id))


@bp.route('/domains/<int:domain_id>/branding', methods=['GET', 'POST'])
@login_required
def admin_domain_branding(domain_id):
    """A domain's branding is edited on the Site page with the domain picked (MT4)."""
    row = db.session.get(SiteDomain, domain_id) or abort(404)
    return redirect(url_for('admin.admin_site', domain=row.id))


# The Misc page (MT4). MISC_SETTINGS are each domain's. JOINING_SETTINGS, who may register and who may read, are each
# domain's too (MT6, MT7), and on a sister need `manage domains`, as do whether and how its members pay
# (DOMAIN_JOINING, never inherited). INSTANCE_WIDE apply to every domain: shown on a sister's page, changed on the
# default domain's.
MISC_SETTINGS = [Setting(name) for name in (
    'enable_downvotes', 'enable_gif_reply_rep_decrease', 'enable_chan_image_filter', 'enable_this_comment_filter',
    'allow_local_image_posts', 'enable_nsfw', 'enable_nsfl', 'community_creation_admin_only', 'reports_email_admins',
    'application_question', 'auto_decline_referrers', 'show_inoculation_block', 'additional_js', 'default_filter',
    'local_feed_all_domains', 'language_id', 'allow_default_user_add_remote_community', 'meme_comms_low_quality',
    'public_modlog',
    'email_verification', 'captcha_enabled', 'captcha_kind', 'referral_generators', 'referral_max_per_code', 'referral_max_per_user',
    'choose_topics', 'filter_selection', 'registration_approved_email', 'allow_video_file_uploads',
    'allow_audio_file_uploads', 'redirect_policy', 'enable_report_em_dash_replies', 'limit_one_em_report_per_user',
    'ban_posts', 'max_album_images')] + [
    Setting('nsfw_country_restriction', upper=True), Setting('auto_decline_countries', upper=True),
    Setting('max_video_upload_mb', 'max_video_upload_bytes', 1048576),
    Setting('max_audio_upload_mb', 'max_audio_upload_bytes', 1048576)]
# Who may register and who may read (MT6, MT7): a sister's may be the default domain's, and need `manage domains` there
JOINING_SETTINGS = [Setting('registration_mode'), Setting('private_instance')]
JOINING = tuple(setting.field for setting in JOINING_SETTINGS)
INSTANCE_WIDE = ('oauth_admin_role', 'log_activitypub_json', 'honeypot', 'ban_check_servers',
                 'cache_remote_images_locally', 'read_posts_cutoff', 'onion_pow_difficulty', 'remote_image_cache_days',
                 'remote_community_themes', 'onion_media_cache_mb', 'onion_media_image_max_mb', 'onion_media_av_max_mb')
# Whether and how a sister's members pay: its own, never the default domain's
DOMAIN_JOINING = ('paid_membership', 'referral_codes', 'registration_offer_id', 'lapse_grace_days')


def may_edit_misc(domain) -> bool:
    """Whether the current user may change something on `domain`'s Misc page: its settings, or, on a sister, who may
    join it and read it."""
    user_id = current_user.get_id()
    return user_access('change instance settings', user_id) or \
        (not domain.is_default and user_access('manage domains', user_id))


def _sister_misc_form(joins: bool) -> type:
    """A sister's Misc form: its settings able to be the default domain's, the instance-wide ones shown only, and who may
    join it and read it, which only `manage domains` changes (shown only to anyone else)."""
    return sister_form(SiteMiscForm, MISC_SETTINGS + JOINING_SETTINGS,
                       shown_only=INSTANCE_WIDE + (() if joins else DOMAIN_JOINING + JOINING),
                       added={name: getattr(DomainSettingsForm, name) for name in DOMAIN_JOINING})



def _load_instance_wide(form, site) -> None:
    form.log_activitypub_json.data = site.log_activitypub_json
    form.honeypot.data = site.honeypot
    form.remote_image_cache_days.data = site.remote_image_cache_days
    form.remote_community_themes.data = get_setting('remote_community_themes', False)
    form.ban_check_servers.data = get_setting('ban_check_servers', '')
    form.cache_remote_images_locally.data = get_setting('cache_remote_images_locally', True)
    form.read_posts_cutoff.data = get_setting('read_posts_cutoff', 180)
    form.onion_pow_difficulty.data = pow_difficulty()
    form.onion_media_cache_mb.data = get_setting('onion_media_cache_bytes', DEFAULT_CACHE_BYTES) // 1048576
    form.onion_media_image_max_mb.data = get_setting('onion_media_image_max_bytes', 20971520) // 1048576
    form.onion_media_av_max_mb.data = get_setting('onion_media_av_max_bytes', 524288000) // 1048576
    role = admin_scopes.admin_role()
    form.oauth_admin_role.data = role.id if role is not None else None


def _save_instance_wide(form, site) -> None:
    if form.oauth_admin_role.data:
        set_setting(admin_scopes.SETTING, form.oauth_admin_role.data)
    site.log_activitypub_json = form.log_activitypub_json.data
    site.honeypot = form.honeypot.data
    if form.remote_image_cache_days.data is not None:
        site.remote_image_cache_days = form.remote_image_cache_days.data
    set_setting('ban_check_servers', form.ban_check_servers.data)
    set_setting('remote_community_themes', bool(form.remote_community_themes.data))
    set_setting('cache_remote_images_locally', form.cache_remote_images_locally.data)
    set_setting('read_posts_cutoff', int(form.read_posts_cutoff.data))
    if form.onion_pow_difficulty.data is not None:
        set_setting(POW_DIFFICULTY_SETTING, form.onion_pow_difficulty.data)
    if form.onion_media_cache_mb.data is not None:
        set_setting('onion_media_cache_bytes', form.onion_media_cache_mb.data * 1048576)
    if form.onion_media_image_max_mb.data is not None:
        set_setting('onion_media_image_max_bytes', form.onion_media_image_max_mb.data * 1048576)
    if form.onion_media_av_max_mb.data is not None:
        set_setting('onion_media_av_max_bytes', form.onion_media_av_max_mb.data * 1048576)


@bp.route('/misc', methods=['GET', 'POST'])
@login_required
def admin_misc():
    """The picked domain's miscellaneous settings (spec 2026-11-20-multitenant-domain-config MT4), and on a sister who
    may join it and who may read it (plan S4, S24). The instance-wide ones are changed on the default domain's page."""
    tenant = tenant_for(may_edit_misc)
    if tenant is None:
        return redirect(url_for('auth.permission_denied'))
    user_id = current_user.get_id()
    whole = user_access('change instance settings', user_id)
    sister = not tenant.is_default
    joins = sister and user_access('manage domains', user_id)
    form_class = _sister_misc_form(joins) if sister else SiteMiscForm
    row = db.session.get(SiteDomain, tenant.domain.id) if sister else None
    # whether and how a sister's members pay: one a post leaves out keeps the row's. Its registration mode and private
    # instance are settings like the rest: left out, they are the default domain's
    form = form_class(data={name: getattr(row, name) for name in DOMAIN_JOINING} if sister else None)
    close_form = CloseInstanceForm()
    site = db.session.get(Site, 1)
    if site is None:
        site = Site()
    settings = MISC_SETTINGS if whole else []
    editable = {setting.field for setting in settings} | \
        (set(JOINING + INSTANCE_WIDE) if whole and not sister else set()) | (set(DOMAIN_JOINING + JOINING) if joins else set())
    form.language_id.choices = select_choices(languages_for_form(all_languages=True))
    form.oauth_admin_role.choices = select_choices([(0, ADMIN_SCOPE_ROLE_DEFAULT)] +
                                                   [(role.id, role.name) for role in Role.query.order_by(Role.name)])
    usable = []
    if sister:
        usable = [offer for offer in offers_on(row.id, row.is_onion) if offer.kind == 'subscription']
        form.registration_offer_id.choices = select_choices([(0, _('None'))] + [(offer.id, offer.title) for offer in usable])
        if form.registration_offer_id.data is None:   # none, as the row's NULL; a post that leaves it out keeps it
            form.registration_offer_id.data = 0
        offer_inheritance(form, form_class, MISC_SETTINGS + JOINING_SETTINGS, effective(default_domain()))
    stored = tenant.stored()
    if not sister and close_form.close_submit.data and close_form.validate():
        before = settings_snapshot()
        # keyed by SECRET_KEY, as v1.9.3 does: two instances sharing one Redis do not close each other
        app_pkg.redis_client.set('pause_federation', '666', ex=86400 * 365 * 10)
        site.registration_mode = 'Closed'
        # No `if close_form.announcement.data:` guard -- announcement carries
        # DataRequired(), so validate() above has already refused an empty one.
        set_setting('announcement', close_form.announcement.data)
        set_setting('announcement_html', markdown_to_html(close_form.announcement.data, anchors_new_tab=False, a_target=""))
        db.session.commit()
        log_settings_changes(current_user, _('Close the instance'), f'admin/misc?domain={tenant.id}', before,
                             tenant.domain.id)
        # "Settings saved." did not say that registration closed and federation paused
        flash(_('The instance is closed: registration is closed, federation is paused and the announcement is shown.'))
    elif form.validate_on_submit():
        before = settings_snapshot()
        refusal = domain_settings_refusal(row, form, {offer.id for offer in usable},
                                          user_access('manage monetization', user_id)) if joins else None
        if refusal is not None:
            flash(refusal, 'error')
        else:
            # A referral generators value not on offer keeps the stored one, as before
            saved = [setting for setting in settings if setting.field != 'referral_generators' or
                     form.referral_generators.data in GENERATOR_CHOICES or (sister and not form.referral_generators.data)]
            if joins:
                saved += JOINING_SETTINGS
            if saved:
                save(form, form_class, saved, tenant.target(), sister)
            if whole and not sister:
                site.registration_mode = form.registration_mode.data
                site.private_instance = form.private_instance.data
                _save_instance_wide(form, site)
            if joins:
                row.set_paid_membership(form.paid_membership.data)
                row.referral_codes = form.referral_codes.data
                row.registration_offer_id = form.registration_offer_id.data or None
                row.lapse_grace_days = form.lapse_grace_days.data
            site.updated = utcnow()
            if site.id is None:
                db.session.add(site)
            db.session.commit()   # the commit clears each domain's memoised configuration (app.domain_config)
            cache.delete_memoized(get_site_as_dict)
            log_settings_changes(current_user, _('Misc settings'), f'admin/misc?domain={tenant.id}', before,
                                 tenant.domain.id)
            flash(_('Settings saved.'))
    elif request.method == 'GET':
        load(form, form_class, MISC_SETTINGS + (JOINING_SETTINGS if sister else []), stored, sister, DEFAULT_DOMAIN_VALUES)
        _load_instance_wide(form, site)
        if not sister:   # a sister's own payment settings came from its row with the form
            form.registration_mode.data = site.registration_mode
            form.private_instance.data = site.private_instance
            form.default_filter.data = form.default_filter.data or 'popular'
    return render_template('admin/misc.html', title=_('Misc settings'), form=form, close_form=close_form, tenant=tenant,
                           editable=editable, inherited=tenant.inherited(), instance_wide=set(INSTANCE_WIDE),
                           needs=dict.fromkeys(DOMAIN_JOINING + (JOINING if sister else ()), 'manage domains'),
                           roles_with=roles_with('change instance settings'))


# The Chooser page (MT4): how the picked domain appears in the instance chooser, and, for every domain, where the list
# comes from and whether this server publishes its own
CHOOSER_SETTINGS = [Setting(name) for name in (
    'enable_instance_chooser', 'elevator_pitch', 'number_of_admins', 'financial_stability', 'daily_backups')]
CHOOSER_INSTANCE_WIDE = ('main_instance_list', 'crawl_known_instances')


def may_change_settings(domain) -> bool:
    return user_access('change instance settings', current_user.get_id())


@bp.route('/instance_chooser', methods=['GET', 'POST'])
@login_required
def admin_instance_chooser():
    """The picked domain's entry in the instance chooser. The list it is shown in is the instance's."""
    tenant = tenant_for(may_change_settings)
    if tenant is None:
        return redirect(url_for('auth.permission_denied'))
    sister = not tenant.is_default
    form_class = sister_form(InstanceChooserForm, CHOOSER_SETTINGS, shown_only=CHOOSER_INSTANCE_WIDE) if sister \
        else InstanceChooserForm
    form = form_class()
    if sister:
        offer_inheritance(form, form_class, CHOOSER_SETTINGS, effective(default_domain()))
    if form.validate_on_submit():
        before = settings_snapshot()
        save(form, form_class, CHOOSER_SETTINGS, tenant.target(), sister)
        if not sister:
            set_setting('main_instance_list', form.main_instance_list.data or 'piefed.social')
            set_setting('crawl_known_instances', form.crawl_known_instances.data)
        db.session.commit()
        log_settings_changes(current_user, _('Instance chooser'), f'admin/instance_chooser?domain={tenant.id}', before,
                             tenant.domain.id)
        flash(_('Settings saved. It might take up to 24 hours before other instances show your changes.'))
    elif request.method == 'GET':
        load(form, form_class, CHOOSER_SETTINGS, tenant.stored(), sister, DEFAULT_DOMAIN_VALUES)
        form.main_instance_list.data = get_setting('main_instance_list', 'piefed.social')
        form.crawl_known_instances.data = get_setting('crawl_known_instances', False)
    editable = {setting.field for setting in CHOOSER_SETTINGS} | (set() if sister else set(CHOOSER_INSTANCE_WIDE))
    return render_template('admin/instance_chooser.html', title=_('Misc settings'), form=form, tenant=tenant,
                           editable=editable, inherited=tenant.inherited(), instance_wide=set(CHOOSER_INSTANCE_WIDE),
                           roles_with=roles_with('change instance settings'))


@bp.route('/federation', methods=['GET', 'POST'])
@login_required
@permission_required('change instance settings')
def admin_federation():
    form = FederationForm()

    if form.validate_on_submit():
        before = settings_snapshot()
        set_setting('use_allowlist', form.federation_mode.data == 'allowlist')
        # D12: only what the text changed is changed, so each block keeps its reason, initiator and date. D929: each
        # domain normalised as the lookups normalise it, for its row and for its cache key alike
        sync_allowlist(form.allowlist.data, current_user)
        sync_blocklist(form.blocklist.data, current_user)

        # update and sync defederation subscriptions (app.shared.admin, which PeerTube's API also calls)
        for line in shared_admin.sync_defederation_subscriptions(form.defederation_subscription.data):
            flash(_('Not subscribed to %(line)s: it names no server.', line=line), 'warning')

        site = db.session.get(Site, 1)    # g.site.* is read only so we need a local copy of the model to save into.
        site.blocked_phrases = form.blocked_phrases.data
        site.allowlist_mode = int(form.allowlist_mode.data)
        site.require_signed_fetch = form.require_signed_fetch.data
        set_setting('actor_blocked_words', form.blocked_actors.data)
        set_setting('actor_bio_blocked_words', form.blocked_bio.data)
        set_setting('block_pages_dev', form.block_pages_dev.data)
        set_setting('hosted_inbox_hosts', form.hosted_inbox_hosts.data)
        set_setting('auto_add_remote_communities', form.auto_add_remote_communities.data)
        set_setting('cross_origin_delete_delay', form.cross_origin_delete_delay.data)
        cache.delete_memoized(blocked_phrases)
        cache.delete_memoized(stored_setting, 'actor_blocked_words')
        cache.delete_memoized(stored_setting, 'hosted_inbox_hosts')
        db.session.commit()
        cache.delete_memoized(get_site_as_dict)   # g.site is read from it: secure mode and allowlist mode apply now
        log_settings_changes(current_user, _('Federation'), 'admin/federation', before)

        flash(_('Admin settings saved'))

    elif request.method == 'GET':
        use_allowlist = get_setting('use_allowlist', False)
        form.federation_mode.data = 'allowlist' if use_allowlist else 'blocklist'
        form.blocklist.data = blocklist_text()
        form.allowlist.data = allowlist_text()
        form.allowlist_mode.data = str(g.site.allowlist_mode)
        form.defederation_subscription.data = '\n'.join([instance.domain for instance in DefederationSubscription.query.all()])
        form.blocked_phrases.data = g.site.blocked_phrases
        form.blocked_actors.data = get_setting('actor_blocked_words', '')
        form.blocked_bio.data = get_setting('actor_bio_blocked_words', '')
        form.block_pages_dev.data = get_setting('block_pages_dev', True)
        form.hosted_inbox_hosts.data = '\n'.join(sorted(hosted_inbox_hosts()))
        form.auto_add_remote_communities.data = get_setting('auto_add_remote_communities', False)
        form.require_signed_fetch.data = g.site.require_signed_fetch
        form.cross_origin_delete_delay.data = cross_origin_delete_delay()

    return render_template('admin/federation.html', title=_('Federation settings'),
                           form=form, current_app_debug=current_app.debug, roles_with=roles_with('change instance settings'))


@bp.route('/federation/preload', methods=['GET', 'POST'])
@login_required
@permission_required('change instance settings')
def admin_federation_preload():
    preload_form = PreLoadCommunitiesForm()

    # this is the pre-load communities button
    if preload_form.pre_load_submit.data and preload_form.validate():
        # how many communities to add
        if preload_form.communities_num.data:
            communities_to_add = preload_form.communities_num.data
        else:
            communities_to_add = 25

        # pull down the community.full.json
        resp = get_request('https://data.lemmyverse.net/data/community.full.json', max_bytes=LEMMYVERSE_MAX_BYTES,
                           max_seconds=LEMMYVERSE_MAX_SECONDS)
        community_json = resp.json()
        resp.close()

        already_known = list(db.session.execute(text('SELECT ap_public_url FROM "community"')).scalars())

        total_count = already_known_count = nsfw_count = low_content_count = low_active_users_count = banned_count = bad_words_count = 0
        candidate_communities = []

        for community in community_json:
            total_count += 1

            # sort out already known communities
            if community['url'] in already_known:
                already_known_count += 1
                continue

            # sort out the nsfw communities
            elif community['nsfw']:
                nsfw_count += 1
                continue

            # sort out any that have less than 100 posts
            elif community['counts']['posts'] < 100:
                low_content_count += 1
                continue

            # sort out any that do not have greater than 500 active users over the past week
            elif community['counts']['users_active_week'] < 500:
                low_active_users_count += 1
                continue

            # sort out any instances we have already banned.
            #
            # instance_banned(), not a membership test against the raw
            # banned_instances rows: that second implementation missed every
            # WILDCARD ban -- a Mastodon-style 'ev*l.com' is a pattern, not a
            # domain, so `'evil.com' in banned_urls` is False -- and did no
            # normalisation, so it also missed anything whose case or trailing
            # dot differed from the stored row. The result was that "preload
            # communities" could subscribe this instance to communities on an
            # instance it had defederated. It is memoized for 150 seconds per
            # domain, so the cost is one query per distinct instance rather
            # than one per community.
            elif instance_banned(community['baseurl']):
                banned_count += 1
                continue

            if is_bad_name(community['name']):
                bad_words_count += 1
                continue

            else:
                candidate_communities.append(community)

        filtered_count = already_known_count + nsfw_count + low_content_count + low_active_users_count + banned_count + bad_words_count
        flash(_('%d out of %d communities were excluded using current filters' % (filtered_count, total_count)))

        # sort the list based on the users_active_week key
        parsed_communities_sorted = sorted(candidate_communities, key=lambda c: c['counts']['users_active_week'],
                                           reverse=True)

        # get the community urls to join
        community_urls_to_join = []

        # if the admin user wants more added than we have, then just add all of them
        if communities_to_add > len(parsed_communities_sorted):
            communities_to_add = len(parsed_communities_sorted)

        # make the list of urls
        for i in range(communities_to_add):
            community_urls_to_join.append(parsed_communities_sorted[i]['url'].lower())

        # loop through the list and send off the follow requests
        # use User #1, the first instance admin

        # NOTE: Subscribing using the admin's alt_profile causes problems:
        # 1. 'Leave' will use the main user name so unsubscribe won't succeed.
        # 2. De-selecting and re-selecting 'vote privately' generates a new alt_user_name every time,
        #    so the username needed for a successful unsubscribe might get lost
        # 3. If the admin doesn't have 'vote privately' selected, the federation JSON will populate
        #    with a blank space for the name, so the subscription won't succeed.
        # 4. Membership is based on user id, so using the alt_profile doesn't decrease the admin's joined communities
        #
        # Therefore, 'main_user_name=False' has been changed to 'admin_preload=True' below

        user = db.session.get(User, 1)
        pre_load_messages = []
        for community in community_urls_to_join:
            # get the relevant url bits
            server, community = extract_domain_and_actor(community)

            # find the community
            new_community = search_for_community('!' + community + '@' + server)
            if not new_community:
                continue
            # subscribe to the community
            # capture the messages returned by do_subscibe
            # and show to user if instance is in debug mode
            if current_app.debug:
                message = do_subscribe(new_community.ap_id, user.id, admin_preload=True)
                pre_load_messages.append(message)
            else:
                do_subscribe.delay(new_community.ap_id, user.id, admin_preload=True)

        if current_app.debug:
            flash(_('Results: %(results)s', results=str(pre_load_messages)))
        else:
            flash(
                ngettext(
                  'Subscription process for %(communities_to_add)d of %(parsed_communities_sorted)d community launched in background, check admin/activities for details',
                  'Subscription process for %(communities_to_add)d of %(parsed_communities_sorted)d communities launched in background, check admin/activities for details',
                  len(parsed_communities_sorted),
                  communities_to_add=communities_to_add, parsed_communities_sorted=len(parsed_communities_sorted)))

        return redirect(url_for('admin.admin_federation_preload'))

    return render_template('admin/federation_preload.html', title=_('Federation settings - preload'),
                           preload_form=preload_form, current_app_debug=current_app.debug,
                           roles_with=roles_with('change instance settings'))


def _json_document(resp) -> dict | None:
    """The JSON object a remote answered with, or None for any other status or body (an empty 421, an HTML error
    page, a list): the remote scan reads a server it does not trust, and its odd answer is a message, not a 500."""
    if resp.status_code != 200:
        return None
    try:
        document = json.loads(resp.text)
    except ValueError:
        return None
    return document if isinstance(document, dict) else None


@bp.route('/federation/remote_scan', methods=['GET', 'POST'])
@login_required
@permission_required('change instance settings')
def admin_federation_remote_scan():
    remote_scan_form = RemoteInstanceScanForm()

    # this is the remote server scan
    if remote_scan_form.remote_scan_submit.data and remote_scan_form.validate():
        # filters to be used later
        already_known = list(db.session.execute(text('SELECT ap_public_url FROM "community"')).scalars())
        is_lemmy = False
        is_mbin = False
        is_piefed = False

        # get the remote_url data
        remote_url = remote_scan_form.remote_url.data.strip()

        # test to make sure its a valid fqdn
        regex_pattern = '^(https:\\/\\/)(?=.{1,255}$)((.{1,63}\\.){1,127}(?![0-9]*$)[a-z0-9-]+\\.?)$'
        result = re.match(regex_pattern, remote_url)
        if result is None:
            flash(_('%(url)s does not appear to be a valid url. Make sure input is '
                    'in the form "https://server-name.tld" without trailing slashes '
                    'or paths.', url=remote_url))
            return redirect(url_for('admin.admin_federation_remote_scan'))

        # check if it's a banned instance
        # Parse the URL
        parsed_url = urlparse(remote_url)
        # Extract the server domain name
        server_domain = parsed_url.netloc
        # instance_banned(), not a membership test against the raw
        # banned_instances rows: that second implementation missed every
        # WILDCARD ban -- a Mastodon-style 'ev*l.com' is a pattern, not a
        # domain -- and did no normalisation, so it also missed a differing
        # case or a trailing dot. Scanning a defederated instance and
        # subscribing to its communities is the thing this check exists to
        # stop.
        if instance_banned(server_domain):
            flash(_('%(url)s is a banned instance.', url=remote_url))
            return redirect(url_for('admin.admin_federation_remote_scan'))

        # plan C4: nothing is fetched from a domain this server hosts, and its communities are ours already
        if is_hosted_uri(remote_url):
            flash(_('%(url)s is one of this server\'s own domains.', url=remote_url))
            return redirect(url_for('admin.admin_federation_remote_scan'))

        # get dry run
        dry_run = remote_scan_form.dry_run.data

        # get the number of follows requested
        communities_requested = remote_scan_form.communities_requested.data

        # get the minimums
        min_posts = remote_scan_form.minimum_posts.data
        min_users = remote_scan_form.minimum_active_users.data

        # get the nodeinfo
        resp = get_request(f'{remote_url}/.well-known/nodeinfo')
        nodeinfo_dict = _json_document(resp)
        if nodeinfo_dict is None:
            flash(_('%(url)s did not answer with a nodeinfo document.', url=remote_url))
            return redirect(url_for('admin.admin_federation_remote_scan'))

        # check the ['links'] for instanceinfo url
        schema2p0 = "http://nodeinfo.diaspora.software/ns/schema/2.0"
        schema2p1 = "http://nodeinfo.diaspora.software/ns/schema/2.1"
        remote_instanceinfo_url = None
        for e in nodeinfo_dict['links']:
            if e['rel'] == schema2p0 or e['rel'] == schema2p1:
                remote_instanceinfo_url = e["href"]

        # The REMOTE server chooses what its nodeinfo document contains, and a
        # document with no 2.0 or 2.1 link left this name unbound -- so the next
        # line raised UnboundLocalError and the admin got a 500 for asking about
        # a server that answered something unexpected. An empty `links` list is
        # enough to do it.
        if remote_instanceinfo_url is None:
            flash(_('%(url)s did not advertise a nodeinfo 2.0 or 2.1 document.',
                    url=remote_url))
            return redirect(url_for('admin.admin_federation_remote_scan'))

        # get the instanceinfo
        # The remote chooses this href: one on our own domains gets the hosted-fetch guard's empty 421 (plan C4)
        resp = get_request(remote_instanceinfo_url)
        instanceinfo_dict = _json_document(resp)
        if instanceinfo_dict is None:
            flash(_('%(url)s did not answer with a nodeinfo document.', url=remote_url))
            return redirect(url_for('admin.admin_federation_remote_scan'))

        # determine the instance software
        instance_software_name = instanceinfo_dict['software']['name']
        # instance_software_version = instanceinfo_dict['software']['version']

        # if the instance is not running lemmy or mbin break for now as
        # we dont yet support others for scanning
        if instance_software_name == "lemmy":
            is_lemmy = True
        elif instance_software_name == "mbin":
            is_mbin = True
        elif instance_software_name == "piefed":
            is_piefed = True
        else:
            flash(_('%(url)s does not appear to be a lemmy, mbin, or piefed instance.',
                    url=remote_url))
            return redirect(url_for('admin.admin_federation'))

        # A page cap for the three paginated scans below. Each loops until a
        # page comes back short, and the REMOTE server decides how long every
        # page is -- so a server that always returns a full page kept the
        # request going forever, holding a worker and growing the holding list
        # without bound. 200 pages is 10,000 communities, past any real
        # instance and still a finite answer for a hostile one.
        max_pages = 200

        if is_lemmy:
            # lemmy has a hard-coded upper limit of 50 commnities
            # in their api response
            # loop through and send off requests to the remote endpoint for 50 communities at a time
            comms_list = []
            page = 1
            get_more_communities = True
            while get_more_communities:
                params = {"sort": "Active", "type_": "Local", "limit": "50", "page": f"{page}", "show_nsfw": "false"}
                resp = get_request(f"{remote_url}/api/v3/community/list", params=params, max_bytes=PAGE_MAX_BYTES)
                page_dict = json.loads(resp.text)
                # get the individual communities out of the communities[] list in the response and
                # add them to a holding list[] of our own
                for c in page_dict["communities"]:
                    comms_list.append(c)
                # check the amount of items in the page_dict['communities'] list
                # if it's lesss than 50 then we know its the last page of communities
                # so we break the loop
                if len(page_dict['communities']) < 50 or page >= max_pages:
                    get_more_communities = False
                else:
                    page += 1

            # filter out the communities
            already_known_count = low_content_count = low_active_users_count = bad_words_count = 0
            candidate_communities = []
            for community in comms_list:
                # sort out already known communities
                if community['community']['actor_id'] in already_known:
                    already_known_count += 1
                    continue
                # sort out any that have less than minimum posts
                elif community['counts']['posts'] < min_posts:
                    low_content_count += 1
                    continue
                # sort out any that do not have greater than the requested active users over the past week
                elif community['counts']['users_active_week'] < min_users:
                    low_active_users_count += 1
                    continue
                if is_bad_name(community['community']['name']):
                    bad_words_count += 1
                    continue
                else:
                    candidate_communities.append(community)

            # get the community urls to join
            community_urls_to_join = []

            # if the admin user wants more added than we have, then just add all of them
            if communities_requested > len(candidate_communities):
                communities_to_add = len(candidate_communities)
            else:
                communities_to_add = communities_requested

            # make the list of urls
            for i in range(communities_to_add):
                community_urls_to_join.append(candidate_communities[i]['community']['actor_id'].lower())

            # if its a dry run, just return the stats
            if dry_run:
                message = f"Dry-Run for {remote_url}: \
                            Local Communities on the server: {len(comms_list)}, \
                            Communities we already have: {already_known_count}, \
                            Communities below minimum posts: {low_content_count}, \
                            Communities below minimum users: {low_active_users_count}, \
                            Candidate Communities based on filters: {len(candidate_communities)}, \
                            Communities to join request: {communities_requested}, \
                            Communities to join based on current filters: {len(community_urls_to_join)}."
                # Not _(message): the f-string above is interpolated BEFORE
                # gettext sees it, so the catalogue is asked for a string
                # containing this scan's own numbers and can never match --
                # D815's shape. This is a diagnostic summary, so it is flashed
                # untranslated rather than pretending otherwise.
                flash(message)
                return redirect(url_for('admin.admin_federation_remote_scan'))

        if is_piefed:
            # loop through and send off requests to the remote endpoint for 50 communities at a time
            comms_list = []
            page = 1
            get_more_communities = True
            while get_more_communities:
                params = {"sort": "Active", "type_": "Local", "limit": "50", "page": f"{page}", "show_nsfw": "false"}
                resp = get_request(f"{remote_url}/api/alpha/community/list", params=params, max_bytes=PAGE_MAX_BYTES)
                page_dict = json.loads(resp.text)
                # get the individual communities out of the communities[] list in the response and
                # add them to a holding list[] of our own
                for c in page_dict["communities"]:
                    comms_list.append(c)
                # check the amount of items in the page_dict['communities'] list
                # if it's less than 50 then we know its the last page of communities
                # so we break the loop
                if len(page_dict['communities']) < 50 or page >= max_pages:
                    get_more_communities = False
                else:
                    page += 1

            # filter out the communities
            already_known_count = low_content_count = low_active_users_count = bad_words_count = 0
            candidate_communities = []
            for community in comms_list:
                # sort out already known communities
                if community['community']['actor_id'] in already_known:
                    already_known_count += 1
                    continue
                # sort out any that have less than minimum posts
                elif community['counts']['post_count'] < min_posts:
                    low_content_count += 1
                    continue

                # sort out any that do not have greater than the requested active users over the past week
                elif community['counts']['active_weekly'] < min_users:
                    low_active_users_count += 1
                    continue

                if is_bad_name(community['community']['name']):
                    bad_words_count += 1
                    continue
                else:
                    candidate_communities.append(community)

            # get the community urls to join
            community_urls_to_join = []

            # if the admin user wants more added than we have, then just add all of them
            if communities_requested > len(candidate_communities):
                communities_to_add = len(candidate_communities)
            else:
                communities_to_add = communities_requested

            # make the list of urls
            for i in range(communities_to_add):
                community_urls_to_join.append(candidate_communities[i]['community']['actor_id'].lower())

            # if its a dry run, just return the stats
            if dry_run:
                message = f"Dry-Run for {remote_url}: \
                            Local Communities on the server: {len(comms_list)}, \
                            Communities we already have: {already_known_count}, \
                            Communities below minimum posts: {low_content_count}, \
                            Communities below minimum users: {low_active_users_count}, \
                            Candidate Communities based on filters: {len(candidate_communities)}, \
                            Communities to join request: {communities_requested}, \
                            Communities to join based on current filters: {len(community_urls_to_join)}."
                # Not _(message): the f-string above is interpolated BEFORE
                # gettext sees it, so the catalogue is asked for a string
                # containing this scan's own numbers and can never match --
                # D815's shape. This is a diagnostic summary, so it is flashed
                # untranslated rather than pretending otherwise.
                flash(message)
                return redirect(url_for('admin.admin_federation_remote_scan'))

        if is_mbin:
            # loop through and send the right number of requests to the remote endpoint for mbin
            # mbin does not have the hard-coded limit, but lets stick with 50 to match lemmy
            mags_list = []
            page = 1
            get_more_magazines = True
            while get_more_magazines:
                params = {"p": f"{page}", "perPage": "50", "sort": "active", "federation": "local",
                          "hide_adult": "hide"}
                resp = get_request(f"{remote_url}/api/magazines", params=params, max_bytes=PAGE_MAX_BYTES)
                page_dict = json.loads(resp.text)
                # get the individual magazines out of the items[] list in the response and
                # add them to a holding list[] of our own
                for m in page_dict['items']:
                    mags_list.append(m)
                # check the amount of items in the page_dict['items'] list
                # if it's lesss than 50 then we know its the last page of magazines
                # so we break the loop
                if len(page_dict['items']) < 50 or page >= max_pages:
                    get_more_magazines = False
                else:
                    page += 1

            # filter out the magazines
            already_known_count = low_content_count = low_subscribed_users_count = bad_words_count = 0
            candidate_communities = []
            for magazine in mags_list:
                # sort out already known communities
                if magazine['apProfileId'] in already_known:
                    already_known_count += 1
                    continue
                # sort out any that have less than minimum posts
                elif magazine['entryCount'] < min_posts:
                    low_content_count += 1
                    continue
                # sort out any that do not have greater than the requested users over the past week
                # mbin does not show active users here, so its based on subscriber count
                elif magazine['subscriptionsCount'] < min_users:
                    low_subscribed_users_count += 1
                    continue
                if is_bad_name(magazine['name']):
                    bad_words_count += 1
                    continue
                else:
                    candidate_communities.append(magazine)

            # get the community urls to join
            community_urls_to_join = []

            # if the admin user wants more added than we have, then just add all of them
            if communities_requested > len(candidate_communities):
                magazines_to_add = len(candidate_communities)
            else:
                magazines_to_add = communities_requested

            # make the list of urls
            for i in range(magazines_to_add):
                community_urls_to_join.append(candidate_communities[i]['apProfileId'].lower())

            # if its a dry run, just return the stats
            if dry_run:
                message = f"Dry-Run for {remote_url}: \
                            Local Magazines on the server: {len(mags_list)}, \
                            Magazines we already have: {already_known_count}, \
                            Magazines below minimum posts: {low_content_count}, \
                            Magazines below minimum users: {low_subscribed_users_count}, \
                            Candidate Magazines based on filters: {len(candidate_communities)}, \
                            Magazines to join request: {communities_requested}, \
                            Magazines to join based on current filters: {len(community_urls_to_join)}."
                # Not _(message): the f-string above is interpolated BEFORE
                # gettext sees it, so the catalogue is asked for a string
                # containing this scan's own numbers and can never match --
                # D815's shape. This is a diagnostic summary, so it is flashed
                # untranslated rather than pretending otherwise.
                flash(message)
                return redirect(url_for('admin.admin_federation_remote_scan'))

        user = db.session.get(User, 1)
        remote_scan_messages = []
        for community in community_urls_to_join:
            # get the relevant url bits
            server, community = extract_domain_and_actor(community)
            # find the community
            new_community = search_for_community('!' + community + '@' + server)
            if not new_community:
                continue
            # subscribe to the community
            # capture the messages returned by do_subscribe
            # and show to user if instance is in debug mode
            if current_app.debug:
                message = do_subscribe(new_community.ap_id, user.id, admin_preload=True)
                remote_scan_messages.append(message)
            else:
                do_subscribe.delay(new_community.ap_id, user.id, admin_preload=True)

        if current_app.debug:
            flash(_('Results: %(results)s', results=str(remote_scan_messages)))
        else:
            flash(
                ngettext(
                  'Based on current filters, the subscription process for %(communities_to_join)d of %(candidate_communities)d community launched in background, check admin/activities for details',
                  'Based on current filters, the subscription process for %(communities_to_join)d of %(candidate_communities)d communities launched in background, check admin/activities for details',
                  len(candidate_communities),
                  communities_to_join=len(community_urls_to_join), candidate_communities=len(candidate_communities)))

        return redirect(url_for('admin.admin_federation_remote_scan'))

    return render_template('admin/federation_remote_scan.html', title=_('Federation settings - remote scan'),
                           remote_scan_form=remote_scan_form, current_app_debug=current_app.debug,
                           roles_with=roles_with('change instance settings'))


@bp.route('/federation/mastodon_scan', methods=['GET', 'POST'])
@login_required
@permission_required('change instance settings')
def admin_federation_mastodon_scan():
    """Bulk-follow accounts from a Mastodon instance's public profile directory.

    The two community scans on this page call Lemmy-family community APIs, which
    Mastodon does not have. This is the people-shaped equivalent: read the opt-in
    directory, filter it, and hand the handles to the existing bulk_follow, which
    resolves each one through search_for_user and follows it.
    """
    mastodon_scan_form = MastodonDirectoryScanForm()

    if mastodon_scan_form.mastodon_scan_submit.data and mastodon_scan_form.validate():
        remote_url = mastodon_scan_form.mastodon_url.data.strip().rstrip('/')

        try:
            software = remote_instance_software(remote_url)
        except Exception:
            flash(_('Could not read nodeinfo from %(url)s.', url=remote_url))
            return redirect(url_for('admin.admin_federation_mastodon_scan'))

        # Not gatekeeping: /api/v1/directory only exists on Mastodon and its close
        # forks. Skipping the check would just move the failure to a 404 later.
        if software != 'mastodon':
            flash(_('%(url)s reports its software as "%(software)s". This scan reads '
                    'Mastodon\'s /api/v1/directory, which other software does not provide.',
                    url=remote_url, software=software))
            return redirect(url_for('admin.admin_federation_mastodon_scan'))

        domain = urlparse(remote_url).netloc

        # The two community scans on this page refuse a banned instance, and so
        # must this one: bulk_follow resolves each handle through
        # search_for_user, which fetches the actor and creates local rows for
        # it, so following accounts on a defederated instance is federating
        # with it. The check was simply absent here.
        if instance_banned(domain):
            flash(_('%(url)s is a banned instance.', url=remote_url))
            return redirect(url_for('admin.admin_federation_mastodon_scan'))

        accounts = fetch_mastodon_directory(remote_url)
        handles, stats = directory_candidates(
            accounts, domain,
            minimum_statuses=mastodon_scan_form.minimum_statuses.data,
            minimum_followers=mastodon_scan_form.minimum_followers.data,
            exclude_bots=mastodon_scan_form.exclude_bots.data,
            limit=mastodon_scan_form.accounts_requested.data)

        if mastodon_scan_form.mastodon_dry_run.data:
            flash(_('Dry run for %(url)s: %(seen)d accounts in the directory, '
                    '%(bots)d bots, %(low_statuses)d below the post minimum, '
                    '%(low_followers)d below the follower minimum, '
                    '%(candidates)d candidates, %(to_follow)d would be followed.',
                    url=remote_url, seen=stats['seen'], bots=stats['bots'],
                    low_statuses=stats['below_minimum_statuses'],
                    low_followers=stats['below_minimum_followers'],
                    candidates=stats['candidates'], to_follow=len(handles)))
            return redirect(url_for('admin.admin_federation_mastodon_scan'))

        if not handles:
            flash(_('No accounts on %(url)s matched those filters.', url=remote_url))
            return redirect(url_for('admin.admin_federation_mastodon_scan'))

        # Follow as user 1, matching the two community scans on this page.
        user = db.session.get(User, 1)
        if current_app.debug:
            bulk_follow(user.id, handles)
        else:
            bulk_follow.delay(user.id, handles)

        flash(_('Following %(num)d accounts from %(url)s in the background.',
                num=len(handles), url=remote_url))
        return redirect(url_for('admin.admin_federation_mastodon_scan'))

    return render_template('admin/federation_mastodon_scan.html',
                           title=_('Federation settings - Mastodon scan'),
                           mastodon_scan_form=mastodon_scan_form,
                           current_app_debug=current_app.debug)


@bp.route('/federation/ban_lists', methods=['GET', 'POST'])
@login_required
@permission_required('change instance settings')
def admin_federation_ban_lists():
    ban_lists_form = ImportExportBannedListsForm()

    # this is the import bans button
    if ban_lists_form.import_submit.data and ban_lists_form.validate():
        import_file = request.files.get('import_file')
        if import_file and import_file.filename != '':
            file_ext = os.path.splitext(import_file.filename)[1]
            if file_ext.lower() != '.json':
                abort(400)
            # D930: read in memory and pass the text on, so the ban list is never written into the served media tree
            contents = import_file.read()
            if ban_list_entries(contents) is None:
                flash(_('That file is not a ban list. Import a .json file exported from this page.'), 'error')
                return redirect(url_for('admin.admin_federation_ban_lists'))
            contents = contents.decode('utf-8')  # ban_list_entries has checked it is UTF-8

            # import bans in background task
            if current_app.debug:
                import_bans_task(contents)
                return redirect(url_for('admin.admin_federation_ban_lists'))
            else:
                import_bans_task.delay(contents)
                flash(_('Ban imports started in a background process.'))
                return redirect(url_for('admin.admin_federation_ban_lists'))
        else:
            flash(_('Ban imports requested, but no json provided.'))
            return redirect(url_for('admin.admin_federation_ban_lists'))

    # this is the export bans button
    elif ban_lists_form.export_submit.data and ban_lists_form.validate():

        ban_lists_dict = {}

        if get_setting('use_allowlist'):
            # get the allowed_instances info
            allowed_instances = []
            already_allowed = AllowedInstances.query.all()
            if len(already_allowed) > 0:
                for aa in already_allowed:
                    allowed_instances.append(aa.domain)
            ban_lists_dict['allowed_instances'] = allowed_instances
        else:
            # get banned_instances info
            banned_instances = []
            instance_bans = BannedInstances.query.all()
            if len(instance_bans) > 0:
                for bi in instance_bans:
                    banned_instances.append(bi.domain)
            ban_lists_dict['banned_instances'] = banned_instances

        # get banned_domains info
        banned_domains = []
        domain_bans = Domain.query.filter_by(banned=True).all()
        if len(domain_bans) > 0:
            for domain in domain_bans:
                banned_domains.append(domain.name)
        ban_lists_dict['banned_domains'] = banned_domains

        # get banned_tags info
        banned_tags = []
        tag_bans = Tag.query.filter_by(banned=True).all()
        if len(tag_bans) > 0:
            for tag_ban in tag_bans:
                tag_dict = {}
                tag_dict['name'] = tag_ban.name
                tag_dict['display_as'] = tag_ban.display_as
                banned_tags.append(tag_dict)
        ban_lists_dict['banned_tags'] = banned_tags

        # get banned_users info
        banned_users = []
        user_bans = User.query.filter_by(banned=True).all()
        if len(user_bans) > 0:
            for user_ban in user_bans:
                banned_users.append(user_ban.ap_id)
        ban_lists_dict['banned_users'] = banned_users

        buffer = BytesIO()
        buffer.write(orjson.dumps(ban_lists_dict))
        buffer.seek(0)

        # send the file to the user as a download
        return send_file(buffer, download_name=f'{current_app.config["SERVER_NAME"]}_bans.json', as_attachment=True,
                         mimetype='application/json')

    return render_template('admin/federation_ban_lists.html', title=_('Federation settings - ban lists'),
                           ban_lists_form=ban_lists_form, current_app_debug=current_app.debug, roles_with=roles_with('change instance settings'))


@celery.task
@acting_as_primary()   # instance-level: the primary domain's, whoever queued it (plan C3)
def import_bans_task(contents):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                # Every section a list of well-formed entries (ban_list_entries). None is a file the view would
                # have refused, which leaves nothing to import.
                contents_json = ban_list_entries(contents)
                if contents_json is None:
                    return

                # .get(key, []) throughout, not contents_json[key]. Each
                # section below commits on its own, so a file missing one key
                # used to leave the database partly updated AND raise -- the
                # worst of both. A section with nothing to import is now a
                # no-op, which is what a partial file means.

                # import allowed_instances
                if get_setting('use_allowlist'):
                    # check for allowed_instances existing and being more than 0 entries
                    # `instances_allowed`, not `instance_allowed`. The latter is
                    # the FUNCTION imported from app.utils, so isinstance(...,
                    # list) was False for every file and the whole allowlist
                    # import silently did nothing -- an instance in allowlist
                    # mode could import a ban list and get no allowed instances
                    # from it, with no error. The `and` short-circuited, so
                    # len() on a function never ran and nothing raised.
                    instances_allowed = contents_json.get('allowed_instances', [])
                    if isinstance(instances_allowed, list) and len(instances_allowed) > 0:
                        # get the existing allows and their domains
                        # compared in canonical_host's spelling, as ban_list_entries gives the entries
                        already_allowed_instances = {canonical_host(row.domain or '')
                                                     for row in AllowedInstances.query.all()}

                        # loop through the instances_allowed
                        for allowed_instance in instances_allowed:
                            # check if we have already allowed this instance
                            if allowed_instance in already_allowed_instances:
                                continue
                            else:
                                # allow the instance
                                db.session.add(AllowedInstances(domain=allowed_instance))
                                already_allowed_instances.add(allowed_instance)
                    # commit to the db
                    db.session.commit()

                # import banned_instances
                else:
                    # check for banned_instances existing and being more than 0 entries
                    instance_bans = contents_json.get('banned_instances', [])
                    if isinstance(instance_bans, list) and len(instance_bans) > 0:
                        # get the existing bans and their domains
                        # compared in canonical_host's spelling, as ban_list_entries gives the entries
                        already_banned_instances = {canonical_host(row.domain or '')
                                                    for row in BannedInstances.query.all()}

                        # loop through the instance_bans
                        for instance_ban in instance_bans:
                            # check if we have already banned this instance
                            if instance_ban in already_banned_instances:
                                continue
                            else:
                                # ban the domain
                                db.session.add(BannedInstances(domain=instance_ban))
                                already_banned_instances.add(instance_ban)
                    # commit to the db
                    db.session.commit()

                # import banned_domains
                # check for banned_domains existing and being more than 0 entries
                domain_bans = contents_json.get('banned_domains', [])
                if isinstance(domain_bans, list) and len(domain_bans) > 0:
                    # get the existing bans and their domains
                    # compared in canonical_host's spelling, as ban_list_entries gives the entries
                    already_banned_domains = {canonical_host(row.name or '')
                                              for row in Domain.query.filter_by(banned=True).all()}

                    # loop through the domain_bans
                    for domain_ban in domain_bans:
                        # check if we have already banned this domain
                        if domain_ban in already_banned_domains:
                            continue
                        else:
                            # ban the domain
                            db.session.add(Domain(name=domain_ban, banned=True))
                            already_banned_domains.add(domain_ban)
                    # commit to the db
                    db.session.commit()

                # import banned_tags
                # check for banned_tags existing and being more than 0 entries
                tag_bans = contents_json.get('banned_tags', [])
                if isinstance(tag_bans, list) and len(tag_bans) > 0:
                    # get the existing bans and their domains
                    already_banned_tags = []
                    already_banned = Tag.query.filter_by(banned=True).all()
                    if len(already_banned) > 0:
                        for ab in already_banned:
                            already_banned_tags.append(ab.name)

                    # loop through the tag_bans
                    for tag_ban in tag_bans:
                        # check if we have already banned this tag
                        if tag_ban['name'] in already_banned_tags:
                            continue
                        else:
                            # ban the domain
                            db.session.add(Tag(name=tag_ban['name'], display_as=tag_ban['display_as'], banned=True))
                    # commit to the db
                    db.session.commit()

                # import banned_users
                # check for banned_users existing and being more than 0 entries
                user_bans = contents_json.get('banned_users', [])
                if isinstance(user_bans, list) and len(user_bans) > 0:
                    # get the existing bans and their domains
                    already_banned_users = []
                    already_banned = User.query.filter_by(banned=True).all()
                    if len(already_banned) > 0:
                        for ab in already_banned:
                            already_banned_users.append(ab.ap_id)

                    # loop through the user_bans
                    for user_ban in user_bans:
                        # check if we have already banned this user
                        if user_ban in already_banned_users:
                            continue
                        else:
                            # ban the user
                            db.session.add(User(user_name=user_ban.split('@')[0], ap_id=user_ban, banned=True))
                    # commit to the db
                    db.session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


@bp.route('/activities', methods=['GET'])
@login_required
@permission_required('change instance settings')
def admin_activities():
    if current_app.config['LOG_ACTIVITYPUB_TO_DB'] is False:
        flash(_('LOG_ACTIVITYPUB_TO_DB is off so no incoming activities are being logged to the database.'), 'warning')

    db.session.query(ActivityPubLog).filter(
        ActivityPubLog.created_at < utcnow() - timedelta(days=3)).delete()
    db.session.commit()

    page = request.args.get('page', 1, type=int)
    result_filter = request.args.get('result', type=str)
    direction_filter = request.args.get('direction', type=str)

    activities = ActivityPubLog.query.order_by(desc(ActivityPubLog.created_at))
    if result_filter:
        activities = activities.filter(ActivityPubLog.result == result_filter)
    if direction_filter:
        activities = activities.filter(ActivityPubLog.direction == direction_filter)

    activities = activities.paginate(page=page, per_page=1000, error_out=False)

    next_url = url_for('admin.admin_activities', page=activities.next_num, result=result_filter,
                       direction=direction_filter) if activities.has_next else None
    prev_url = url_for('admin.admin_activities', page=activities.prev_num, result=result_filter,
                       direction=direction_filter) if activities.has_prev and page != 1 else None

    return render_template('admin/activities.html', title=_('ActivityPub Log'), next_url=next_url, prev_url=prev_url,
                           activities=activities, roles_with=roles_with('change instance settings'))


@bp.route('/activity_json/<int:activity_id>')
@login_required
@permission_required('change instance settings')
def activity_json(activity_id):
    activity = db.session.get(ActivityPubLog, activity_id) or abort(404)

    raw_json = activity.activity_json

    # Try pretty printing
    try:
        parsed = json.loads(raw_json)
        pretty_json = json.dumps(parsed, indent=2, ensure_ascii=False)
        is_valid_json = True
    except Exception:
        # Fall back to just keeping raw json
        pretty_json = raw_json
        is_valid_json = False

    if is_valid_json:
        # Escaped: a valid document still carries a peer's strings, and v1.8.10 wrote them in as markup
        json_html = Markup('<pre><code>\n{}\n</code></pre>').format(pretty_json)
    else:
        # D1383. This arm is reached precisely when the body did NOT parse, so
        # `pretty_json` is the peer's bytes verbatim, and it was wrapped in a
        # SINGLE backtick -- the weakest delimiter markdown has. Measured, one
        # backtick in the body closed the span and the rest was rendered as
        # markdown:
        #
        #     <code>{"a": "</code> <img loading="lazy" src="x"/>
        #     <strong>bold</strong> <code>"}</code>
        #
        # `markdown_to_html` ends in `allowlist_html`, so this is markup
        # injection rather than script: an attacker-chosen image (which fetches
        # from their server when an admin opens the page) and attacker-chosen
        # links, on the page an admin uses to inspect suspicious federation --
        # and the body they most want to read comes out garbled.
        #
        # Escaped into a `<pre><code>` directly instead of going through markdown
        # at all, which is the arm app/post/routes.py's source view already uses
        # for a body it cannot safely fence.
        json_html = Markup('<pre><code>{}</code></pre>').format(pretty_json)

    return render_template('admin/activity_json.html', title=_('Activity JSON'), json_html=json_html,
        activity=activity, current_app=current_app, skip_protocol_replacement=True, roles_with=roles_with('change instance settings'))


@bp.route('/activity_json/<int:activity_id>/replay')
@login_required
@permission_required('change instance settings')
def activity_replay(activity_id):
    activity = db.session.get(ActivityPubLog, activity_id) or abort(404)
    # replaying skips signature verification, so never replay something that failed it
    if activity.exception_message and activity.exception_message.startswith(SIGNATURE_FAILURE_MESSAGES):
        return _('Not replayed: this activity failed signature verification when it arrived.'), 400
    if activity.exception_message and activity.exception_message.startswith(UNVERIFIED_LOG_MESSAGES):
        return _('Not replayed: this activity was logged before its signature was checked.'), 400
    # R-LDDOWNGRADE: accepted on an LD signature, which needs an origin refetch that replay does not do
    if activity.exception_message and activity.exception_message.startswith(LD_SIGNED_LOG_PREFIX):
        return _('Not replayed: this activity was accepted on an LD signature, which replay cannot re-check.'), 400
    request_json = json.loads(activity.activity_json)
    replay_inbox_request(request_json)

    return 'Ok'


@bp.route('/communities', methods=['GET'])
@login_required
@permission_held_anywhere('administer communities pages')
def admin_communities():
    scope = scope_for('administer communities pages')
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '')
    sort_by = request.args.get('sort_by', 'title ASC')
    page_length = 500
    if current_user.page_length and current_user.page_length < page_length:
        page_length = current_user.page_length

    communities = without_local_only_actors(Community.query.filter(scope.clause(Community.site_domain_id)), Community)   # F6
    if search:
        communities = communities.filter(or_(Community.title.ilike(f"%{search}%"), Community.ap_id.ilike(f"%{search}%")))
    communities = communities.order_by(safe_order_by(sort_by, Community, {'title', 'topic_id', 'subscriptions_count',
                                                                          'show_popular', 'show_all', 'post_count',
                                                                          'content_retention', 'nsfw', 'post_reply_count', 'last_active'}))
    communities = communities.paginate(page=page, per_page=page_length, error_out=False)

    next_url = url_for('admin.admin_communities', page=communities.next_num, search=search,
                       sort_by=sort_by) if communities.has_next else None
    prev_url = url_for('admin.admin_communities', page=communities.prev_num, search=search,
                       sort_by=sort_by) if communities.has_prev and page != 1 else None

    return render_template('admin/communities.html', title=_('Communities'), next_url=next_url, prev_url=prev_url,
                           communities=communities, deletions=pending_deletions(c.id for c in communities.items),
                           search=search, sort_by=sort_by, roles_with=roles_with('administer communities pages')
                           )


@bp.route('/communities/no-topic', methods=['GET'])
@login_required
@permission_held_anywhere('administer communities pages')
def admin_communities_no_topic():
    scope = scope_for('administer communities pages')
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '')

    communities = without_local_only_actors(Community.query.filter(Community.topic_id == None,
                                                                   scope.clause(Community.site_domain_id)), Community)   # F6
    if search:
        communities = communities.filter(Community.title.ilike(f"%{search}%"))
    communities = communities.order_by(-Community.post_count).paginate(page=page, per_page=1000, error_out=False)

    next_url = url_for('admin.admin_communities_no_topic', page=communities.next_num) if communities.has_next else None
    prev_url = url_for('admin.admin_communities_no_topic', page=communities.prev_num) if communities.has_prev and page != 1 else None

    return render_template('admin/communities.html', title=_('Communities with no topic'), next_url=next_url,
                           prev_url=prev_url,
                           communities=communities, deletions=pending_deletions(c.id for c in communities.items), roles_with=roles_with('administer communities pages'))


@bp.route('/communities/low-quality', methods=['GET'])
@login_required
@permission_held_anywhere('administer communities pages')
def admin_communities_low_quality():
    scope = scope_for('administer communities pages')
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '')

    communities = without_local_only_actors(Community.query.filter(Community.low_quality == True,
                                                                   scope.clause(Community.site_domain_id)), Community)   # F6
    if search:
        communities = communities.filter(Community.title.ilike(f"%{search}%"))
    communities = communities.order_by(-Community.post_count).paginate(page=page, per_page=1000, error_out=False)

    next_url = url_for('admin.admin_communities_low_quality',
                       page=communities.next_num) if communities.has_next else None
    prev_url = url_for('admin.admin_communities_low_quality',
                       page=communities.prev_num) if communities.has_prev and page != 1 else None

    return render_template('admin/communities.html', title=_('Communities with low_quality == True'), next_url=next_url,
                           prev_url=prev_url,
                           communities=communities, deletions=pending_deletions(c.id for c in communities.items), roles_with=roles_with('administer communities pages'))


@bp.route('/communities/un-moderated', methods=['GET'])
@login_required
@permission_held_anywhere('administer communities pages')
def admin_communities_unmoderated():
    scope = scope_for('administer communities pages')
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '')

    communities = without_local_only_actors(Community.query.filter(Community.un_moderated == True,
                                                                   scope.clause(Community.site_domain_id)), Community)   # F6
    if search:
        communities = communities.filter(Community.title.ilike(f"%{search}%"))
    communities = communities.order_by(-Community.post_count).paginate(page=page, per_page=1000, error_out=False)

    next_url = url_for('admin.admin_communities_unmoderated',
                       page=communities.next_num) if communities.has_next else None
    prev_url = url_for('admin.admin_communities_unmoderated',
                       page=communities.prev_num) if communities.has_prev and page != 1 else None

    flash(_('A community is considered unmoderated when mods have been inactive for 3 months or are bots.'))

    return render_template('admin/communities.html', title=_('Unmoderated communities'), next_url=next_url,
                           prev_url=prev_url,
                           communities=communities, deletions=pending_deletions(c.id for c in communities.items), roles_with=roles_with('administer communities pages'))


@bp.route('/community/<int:community_id>/edit', methods=['GET', 'POST'])
@login_required
@permission_held_anywhere('administer communities pages')
def admin_community_edit(community_id):
    form = EditCommunityForm()
    community = db.session.get(Community, community_id) or abort(404)
    if not user_access('administer communities pages', current_user.get_id(), on=community):
        return redirect(url_for('auth.permission_denied'))
    old_topic_id = community.topic_id if community.topic_id else None
    form.topic.choices = select_choices(topics_for_form(0))
    form.languages.choices = select_choices(languages_for_form(all_languages=True))
    hold_community_text(form, community, current_user)
    if form.validate_on_submit():
        # D1370. `community.name` is half of a local community's ActivityPub identity:
        # `admin_community_move`, which the template links to from this very page,
        # rewrites six URLs and `ap_domain` when it changes the name. This route wrote
        # the name alone, so renaming a local community here left `ap_profile_id` and
        # the rest pointing at `/c/<oldname>` -- a URL that no longer resolves, while
        # every outbound activity went on citing it.
        #
        # Only a LOCAL community's URLs are ours to rewrite: a remote one's belong to
        # the server that publishes it, and the template already warns that its
        # settings are overwritten from there.
        if community.is_local() and form.url.data != community.name:
            home = community.home_domain()   # renamed on its own domain (plan C3)
            base = f"{domain_base_url(home)}/c/{form.url.data}"
            community.ap_profile_id = base
            community.ap_public_url = base
            community.ap_followers_url = f'{base}/followers'
            community.ap_featured_url = f'{base}/featured'
            community.ap_moderators_url = f'{base}/moderators'
            community.ap_domain = domain_authority(home)
        community.name = form.url.data
        community.title = form.title.data
        link_base = object_base(community)   # a local-only host's links go onto its federating base (plan C3)
        community.description = canonicalise_text(form.description.data, link_base)
        community.description_html = markdown_to_html(form.description.data, link_base=link_base)
        community.rules = canonicalise_text(form.rules.data, link_base)
        community.nsfw = form.nsfw.data
        community.ai_generated = form.ai_generated.data
        pending = deletion_pending(community.id)
        if pending is None:
            community.banned = form.banned.data
        else:   # hidden until restored or deleted (usability D8): the box is what a restore puts back
            pending.was_banned = form.banned.data
        community.local_only = form.local_only.data
        community.restricted_to_mods = form.restricted_to_mods.data
        community.new_mods_wanted = form.new_mods_wanted.data
        community.show_popular = form.show_popular.data
        community.show_all = form.show_all.data
        community.low_quality = form.low_quality.data
        community.content_retention = form.content_retention.data
        community.topic_id = form.topic.data if form.topic.data > 0 else None
        community.default_layout = form.default_layout.data
        community.posting_warning = sanitise_posting_warning(form.posting_warning.data)  # D1377
        community.posting_warning_override = form.posting_warning_override.data
        community.ignore_remote_language = form.ignore_remote_language.data
        community.ignore_remote_gen_ai = form.ignore_remote_gen_ai.data
        community.always_translate = form.always_translate.data
        community.can_be_archived = form.can_be_archived.data
        community.downvote_accept_mode = form.downvote_accept_mode.data

        # Both new images are stored before anything old is touched, and a banner save_banner_file refuses (its
        # 400) deletes the icon just stored for it, so a refused upload leaves the community's images as they
        # were. The old files are deleted only once the edit is committed, below.
        new_icon = new_banner = None
        icon_file = request.files.get('icon_file')
        if icon_file and icon_file.filename != '':
            new_icon = save_icon_file(icon_file)
        banner_file = request.files.get('banner_file')
        if banner_file and banner_file.filename != '':
            try:
                new_banner = save_banner_file(banner_file)
            except Exception:
                if new_icon:
                    new_icon.delete_from_disk(purge_cdn=False)
                raise
        replaced = []
        if new_icon:
            if community.icon_id:
                replaced.append(community.icon)
            community.icon = new_icon
        if new_banner:
            if community.image_id:
                replaced.append(community.image)
            community.image = new_banner

        # Languages of the community
        db.session.execute(text('DELETE FROM "community_language" WHERE community_id = :community_id'),
                           {'community_id': community_id})
        for language_choice in form.languages.data:
            community.languages.append(db.session.get(Language, language_choice))
        # Always include the undetermined language, so posts with no language will be accepted
        community.languages.append(Language.query.filter(Language.code == 'und').first())
        db.session.commit()
        for old_file in replaced:
            old_file.delete_from_disk()

        if community.topic_id != old_topic_id:
            if community.topic_id:
                community.topic.num_communities = community.topic.communities.count()
            if old_topic_id:
                topic = db.session.get(Topic, old_topic_id)
                if topic:
                    topic.num_communities = topic.communities.count()
            db.session.commit()

        flash(_('Saved'))
        return redirect(url_for('admin.admin_communities'))
    else:
        if not community.is_local():
            flash(_('This is a remote community - most settings here will be regularly overwritten with data from the original server.'), 'warning')
        form.url.data = community.name
        form.title.data = community.title
        form.description.data = community.description
        form.rules.data = community.rules
        form.nsfw.data = community.nsfw
        form.ai_generated.data = community.ai_generated
        pending = deletion_pending(community.id)
        form.banned.data = pending.was_banned if pending else community.banned
        form.local_only.data = community.local_only
        form.new_mods_wanted.data = community.new_mods_wanted
        form.restricted_to_mods.data = community.restricted_to_mods
        form.show_popular.data = community.show_popular
        form.show_all.data = community.show_all
        form.low_quality.data = community.low_quality
        form.content_retention.data = community.content_retention
        form.topic.data = community.topic_id if community.topic_id else None
        form.default_layout.data = community.default_layout
        form.posting_warning.data = community.posting_warning
        form.posting_warning_override.data = community.posting_warning_override
        form.languages.data = community.language_ids()
        form.ignore_remote_language.data = community.ignore_remote_language
        form.ignore_remote_gen_ai.data = community.ignore_remote_gen_ai
        form.always_translate.data = community.always_translate
        form.can_be_archived.data = community.can_be_archived
        form.downvote_accept_mode.data = community.downvote_accept_mode
    return render_template('admin/edit_community.html', title=_('Edit community'), form=form, community=community,
                           roles_with=roles_with('administer communities pages'))


@bp.route('/community/<int:community_id>/delete', methods=['GET', 'POST'])
@login_required
@permission_held_anywhere('administer communities pages')
def admin_community_delete(community_id):
    community = db.session.get(Community, community_id) or abort(404)
    if not user_access('administer communities pages', current_user.get_id(), on=community):
        return redirect(url_for('auth.permission_denied'))

    # A confirmation page that names the community and what goes with it, the community's name typed back, and a
    # reason for the modlog. This was one generic "Are you sure?", and a deletion left no record of who or why.
    form = DeleteCommunityForm()
    if form.validate_on_submit():
        if form.confirm_name.data.strip().lower() != community.name.lower():
            form.confirm_name.errors.append(_('That is not the name of this community.'))
        else:
            # Hidden now and deleted for good after the grace period, unless an admin restores it (usability D8).
            # Logged now, by the admin who asked (Community.delete_dependencies later clears the entry's community, so
            # the name is kept in its text).
            pending = schedule_deletion(community, current_user, form.reason.data)
            flash(_('%(name)s is hidden now, and will be deleted on %(date)s. Until then it can be restored from '
                    'this list.', name=community.display_name(), date=pending.due_at.strftime('%Y-%m-%d')))
            return redirect(url_for('admin.admin_communities'))

    return render_template('admin/community_delete.html', title=_('Delete %(name)s', name=community.display_name()),
                           community=community, form=form, grace_days=GRACE_DAYS)


@bp.route('/community/<int:community_id>/restore', methods=['POST'])
@login_required
@permission_held_anywhere('administer communities pages')
def admin_community_restore(community_id):
    """Call off a community's scheduled deletion (usability D8)."""
    community = db.session.get(Community, community_id) or abort(404)
    if not user_access('administer communities pages', current_user.get_id(), on=community):
        return redirect(url_for('auth.permission_denied'))
    if restore(community, current_user):
        flash(_('%(name)s is restored, and will not be deleted.', name=community.display_name()))
    else:
        flash(_('%(name)s was not waiting to be deleted.', name=community.display_name()), 'warning')
    return redirect(url_for('admin.admin_communities'))


def delete_due_communities() -> int:
    """The daily job: delete each community whose grace period is over (usability D8). The number handed to the
    deletion."""
    due = [row.community_id for row in CommunityDeletion.query.filter(CommunityDeletion.due_at <= utcnow())]
    for community_id in due:
        unsubscribe_everyone_then_delete(community_id)
    return len(due)


@celery.task
def delete_due_communities_task():
    with current_app.app_context():
        delete_due_communities()


def unsubscribe_everyone_then_delete(community_id):
    if current_app.debug:
        unsubscribe_everyone_then_delete_task(community_id)
    else:
        unsubscribe_everyone_then_delete_task.delay(community_id)


@celery.task
def unsubscribe_everyone_then_delete_task(community_id):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                # db.session throughout, as v1.9.3: the task session under Celery (patch_db_session), and the
                # request's in debug mode, where delete_dependencies' db.session would not be this session
                community = db.session.get(Community, community_id)
                if community is None:   # gone already: deleted another way while it waited
                    return
                if not community.is_local():
                    members = db.session.query(CommunityMember).filter_by(community_id=community_id).all()
                    for member in members:
                        user = db.session.get(User, member.user_id)
                        unsubscribe_from_community(community, user)
                    sleep(5)
                else:
                    # todo: federate delete of local community out to all following instances
                    ...

                discovery_sync.forget_synced_community(community)
                community.delete_dependencies()
                db.session.delete(community)  # todo: when a remote community is deleted it will be able to be re-created by using the 'Add remote' function. Not ideal. Consider soft-delete.
                db.session.commit()
        except Exception:
            db.session.rollback()
            session.rollback()
            raise
        finally:
            session.close()


@bp.route('/topics', methods=['GET'])
@login_required
@permission_required('manage topics')
def admin_topics():
    topics = topic_tree()
    return render_template('admin/topics.html', title=_('Topics'), topics=topics,
                           roles_with=roles_with('manage topics'))


@bp.route('/topics/export', methods=['GET'])
@login_required
@permission_required('manage topics')
def admin_topics_export():
    topics = topic_tree()

    # Convert topic tree to JSON-serializable format
    topics_data = serialize_topic_tree(topics)
    
    # Create JSON buffer for send_file to use
    buffer = BytesIO()
    buffer.write(orjson.dumps(topics_data, option=orjson.OPT_INDENT_2))
    buffer.seek(0)
    
    return send_file(
        buffer, 
        download_name=f'{current_app.config["SERVER_NAME"]}_topics.json', 
        as_attachment=True,
        mimetype='application/json'
    )


@bp.route('/topics/import', methods=['GET', 'POST'])
@login_required
@permission_required('manage topics')
def admin_topics_import():
    form = TopicImportForm()
    if form.validate_on_submit():
        import_file = form.import_file.data
        
        if import_file:
            file_content = import_file.read()
            
            try:
                topics_data = orjson.loads(file_content)

                for topic_data in topics_data:
                    create_topic_and_children(topic_data, None)
                
                db.session.commit()
                
                cache.delete_memoized(menu_topics)
                cache.delete_memoized(topic_tree)
                
                flash(_('Topics imported successfully!'))
                return redirect(url_for('admin.admin_topics'))
                
            except Exception as e:
                current_app.logger.error(f"Error importing topics: {e}")
                flash(_('Error importing topics: %(error)s', error=str(e)), 'error')
                if current_app.debug:
                    raise e
        else:
            flash(_('No file uploaded'), 'error')
    
    return render_template('admin/topic_import.html', title=_('Topic import'), form=form,
                           roles_with=roles_with('manage topics'))


@bp.route('/topic/add', methods=['GET', 'POST'])
@login_required
@permission_required('manage topics')
def admin_topic_add():
    form = EditTopicForm()
    form.parent_id.choices = select_choices(topics_for_form(0))
    if form.validate_on_submit():
        countries = form.countries.data.split('\n')
        countries = [c.strip() for c in countries if c.strip()]
        topic = Topic(name=form.name.data, machine_name=slugify(form.machine_name.data.strip()), num_communities=0,
                      show_posts_in_children=form.show_posts_in_children.data, countries=countries)
        if form.parent_id.data and form.parent_id.data != -1:
            topic.parent_id = form.parent_id.data
        else:
            topic.parent_id = None
        db.session.add(topic)
        db.session.commit()
        cache.delete_memoized(menu_topics)

        flash(_('Saved'))
        return redirect(url_for('admin.admin_topics'))

    return render_template('admin/edit_topic.html', title=_('Add topic'), form=form,
                           roles_with=roles_with('manage topics'))


@bp.route('/topic/<int:topic_id>/edit', methods=['GET', 'POST'])
@login_required
@permission_required('manage topics')
def admin_topic_edit(topic_id):
    form = EditTopicForm()
    topic = db.session.get(Topic, topic_id) or abort(404)
    form.parent_id.choices = select_choices(topics_for_form(topic_id))
    if form.validate_on_submit():
        countries = form.countries.data.split('\n')
        countries = [c.strip() for c in countries if c.strip()]
        topic.name = form.name.data
        topic.num_communities = topic.communities.count()
        topic.machine_name = slugify(form.machine_name.data.strip())
        topic.show_posts_in_children = form.show_posts_in_children.data
        topic.countries = countries
        if form.parent_id.data > 0:
            topic.parent_id = form.parent_id.data
        else:
            topic.parent_id = None
        db.session.commit()
        cache.delete_memoized(menu_topics)
        flash(_('Saved'))
        return redirect(url_for('admin.admin_topics'))
    else:
        form.name.data = topic.name
        form.machine_name.data = topic.machine_name
        form.parent_id.data = topic.parent_id
        form.show_posts_in_children.data = topic.show_posts_in_children
        if topic.countries and len(topic.countries):
            form.countries.data = "\n".join(topic.countries)
    return render_template('admin/edit_topic.html', title=_('Edit topic'), form=form, topic=topic,
                           roles_with=roles_with('manage topics'))


@bp.route('/topic/<int:topic_id>/delete', methods=['POST'])
@login_required
@permission_required('manage topics')
def admin_topic_delete(topic_id):
    topic = db.session.get(Topic, topic_id) or abort(404)
    topic.num_communities = topic.communities.count()
    if topic.num_communities == 0:
        # D1310. `Topic.parent_id` is a plain Integer with no foreign key, so
        # deleting a parent left its children naming a row that is gone --
        # `topic_tree` roots on `parent_id is None` and files everything else
        # under its parent, so those children silently disappeared from the
        # topics screen and the menu. They move up to where their parent was.
        for child in Topic.query.filter(Topic.parent_id == topic.id).all():
            child.parent_id = topic.parent_id
        db.session.delete(topic)
        flash(_('Topic deleted'))
    else:
        # D1309. The category was inside `_()` rather than beside it, and
        # `flask_babel.gettext` takes no second positional argument: refusing
        # this delete was `TypeError: Domain.gettext() takes 2 positional
        # arguments but 3 were given`, a 500. The refusal matters -- `Topic.
        # communities` cascades "all, delete-orphan", so deleting a topic that
        # still has communities would take the communities with it.
        flash(_('Cannot delete topic with communities assigned to it.'), 'error')
    db.session.commit()

    cache.delete_memoized(menu_topics)

    return redirect(url_for('admin.admin_topics'))


@bp.route('/referrals', methods=['GET'])
@login_required
@permission_held_anywhere('administer all users')
def admin_referrals():
    scope = scope_for('administer all users')
    """Who referred whom (spec 2026-10-31 RC13), newest first; `?by=<user name>` narrows it to one referrer."""
    page = request.args.get('page', 1, type=int)
    referrer_name = request.args.get('by', '').strip()
    referrer = aliased(User)
    rows = Referral.query.outerjoin(referrer, Referral.referrer_id == referrer.id).filter(scope.user_clause(Referral.referred_id))
    if referrer_name:
        rows = rows.filter(func.lower(referrer.user_name) == referrer_name.lower())
    rows = rows.order_by(desc(Referral.created_at)).paginate(page=page, per_page=100, error_out=False)
    next_url = url_for('admin.admin_referrals', page=rows.next_num, by=referrer_name) if rows.has_next else None
    prev_url = url_for('admin.admin_referrals', page=rows.prev_num, by=referrer_name) if rows.has_prev else None
    # Each referrer's paying referred members (organizer reward, spec 2026-12-17 D2), in one query for the page. The
    # count spans every domain, so only a holder on the whole instance is shown it.
    referrers = {row.referrer_id for row in rows.items if row.referrer_id}
    paying = paying_referrals_by(referrers) if scope.unfiltered else None
    free = free_until_by(referrers) if scope.unfiltered else None   # and until when each is free (D5)
    return render_template('admin/referrals.html', title=_('Referrals'), referrals=rows, by=referrer_name,
                           next_url=next_url, prev_url=prev_url, paying=paying, free=free)


@bp.route('/users', methods=['GET'])
@login_required
@permission_held_anywhere('administer all users')
def admin_users():
    scope = scope_for('administer all users')
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '')
    local_remote = request.args.get('local_remote', '')
    sort_by = request.args.get('sort_by', 'last_seen DESC')
    last_seen = request.args.get('last_seen', 0, type=int)
    verified = request.args.get('verified', '')
    # Who pays is monetization's business, which is held instance-wide or not at all (not scopable)
    show_subscriptions = user_access('manage monetization', current_user.get_id())
    subscription = request.args.get('subscription', '')
    if subscription not in SUBSCRIPTION_FILTERS or not show_subscriptions:
        subscription = ''
    page_length = 500
    if current_user.page_length and current_user.page_length < page_length:
        page_length = current_user.page_length

    sort_by_btn = request.args.get('sort_by_btn', '')
    if sort_by_btn:
        return redirect(url_for('admin.admin_users', page=page, search=search, local_remote=local_remote, sort_by=sort_by_btn,
                                last_seen=last_seen, verified=verified, subscription=subscription))

    users = without_local_only_actors(User.query.filter_by(deleted=False).filter(scope.clause(User.site_domain_id)), User)   # F6
    if local_remote == 'local':
        users = users.filter_by(ap_id=None)
    elif local_remote == 'remote':
        users = users.filter(User.ap_id != None)
    if search:
        users = users.filter(or_(User.email.ilike(f"%{search}%"), User.user_name.ilike(f"%{search}%")))
    if last_seen > 0:
        users = users.filter(User.last_seen > utcnow() - timedelta(days=last_seen))
    if 'attitude' in sort_by:
        users = users.filter(User.attitude != None)
    if verified == 'verified':
        users = users.filter(User.verified == True)
    elif verified == 'unverified':
        users = users.filter(User.verified == False)
    if subscription:
        users = users.filter(subscription_filter(subscription))
    users = users.order_by(safe_order_by(sort_by, User, {'user_name', 'banned', 'reports', 'attitude', 'reputation', 'created', 'last_seen'}))
    users = users.paginate(page=page, per_page=page_length, error_out=False)

    # `verified` is carried through like every other filter. Leaving it out
    # meant paging past the first page silently dropped it and showed the
    # unfiltered list under a heading that still said otherwise.
    next_url = url_for('admin.admin_users', page=users.next_num, search=search, local_remote=local_remote,
                       sort_by=sort_by, last_seen=last_seen, verified=verified,
                       subscription=subscription) if users.has_next else None
    prev_url = url_for('admin.admin_users', page=users.prev_num, search=search, local_remote=local_remote,
                       sort_by=sort_by, last_seen=last_seen, verified=verified,
                       subscription=subscription) if users.has_prev and page != 1 else None
    # A remote account can't subscribe here, so only local ones are looked up
    subscriptions = subscription_statuses([user.id for user in users.items if user.is_local()]) \
        if show_subscriptions else {}

    return render_template('admin/users.html', title=_('Users'), next_url=next_url, prev_url=prev_url, users=users,
                           local_remote=local_remote, search=search, sort_by=sort_by, last_seen=last_seen,
                           user_notes=user_notes(current_user.get_id()), verified=verified,
                           subscription=subscription, subscriptions=subscriptions,
                           show_subscriptions=show_subscriptions,
                           can_add_user=bool(creatable_domains()),
                           roles_with=roles_with('administer all users'))


@bp.route('/content', methods=['GET'])
@login_required
@permission_held_anywhere('administer communities pages')
def admin_content():
    scope = scope_for('administer communities pages')
    page = request.args.get('page', 1, type=int)
    replies_page = request.args.get('replies_page', 1, type=int)
    posts_replies = request.args.get('posts_replies', '')
    if get_setting('ban_posts', False):
        show = request.args.get('show', 'approval')
    else:
        show = request.args.get('show', 'trash')
    days = request.args.get('days', 3, type=int)

    # D1382. `title` was assigned only inside the three `show` branches and then
    # passed to the template, so any other value was
    # `UnboundLocalError: cannot access local variable 'title'` -- a 500. The
    # chain is case-sensitive, so `?show=TRASH` was enough; measured, along with
    # `?show=bogus` and `?show=`. `show` is also reflected into the four
    # pagination `url_for` calls below, so an unrecognised value propagated into
    # every link on the page.
    #
    # Normalised to the default this line already names rather than guarded at
    # the template, and the last branch is an `else` so the chain is total: a
    # value added to this tuple without a branch of its own shows the deleted
    # view instead of crashing.
    if show not in ('trash', 'spammy', 'deleted', 'approval'):
        show = 'trash'

    posts = Post.query.join(User, User.id == Post.user_id).filter(Post.deleted == False,
                                                                  visible_to_clause(Post, None))
    if show == 'approval':
        posts = posts.filter(Post.status == POST_STATUS_REVIEWING)
    else:
        posts = posts.filter(Post.status > POST_STATUS_REVIEWING)

    post_replies = PostReply.query.join(User, User.id == PostReply.user_id).filter(PostReply.deleted == False,
                                                                             visible_to_clause(PostReply, None))
    if show == 'trash':
        title = _('Bad / Most downvoted')
        posts = posts.filter(Post.down_votes > 1, Post.score < 10)
        if days > 0:
            posts = posts.filter(Post.posted_at > utcnow() - timedelta(days=days))
        posts = posts.order_by(Post.score)
        post_replies = post_replies.filter(PostReply.down_votes > 1, PostReply.score < 10)
        if days > 0:
            post_replies = post_replies.filter(PostReply.posted_at > utcnow() - timedelta(days=days))
        post_replies = post_replies.order_by(PostReply.score)
    elif show == 'spammy':
        title = _('Likely spam')
        posts = posts.filter(Post.score <= 0)
        if days > 0:
            posts = posts.filter(Post.posted_at > utcnow() - timedelta(days=days),
                                 User.created > utcnow() - timedelta(days=days))
        posts = posts.order_by(Post.score)
        post_replies = post_replies.filter(PostReply.score <= 0)
        if days > 0:
            post_replies = post_replies.filter(PostReply.posted_at > utcnow() - timedelta(days=days),
                                               User.created > utcnow() - timedelta(days=days))
        post_replies = post_replies.order_by(PostReply.score)
    elif show == 'approval':
        title = _('Approval queue')
        posts = posts.order_by(Post.posted_at)
        post_replies = post_replies.filter(PostReply.instance_id == -1)
    else:                                   # 'deleted'
        title = _('Deleted content')
        posts = Post.query.filter(Post.deleted == True, visible_to_clause(Post, None))
        if days > 0:
            posts = posts.filter(Post.posted_at > utcnow() - timedelta(days=days))
        posts = posts.order_by(desc(Post.posted_at))
        post_replies = PostReply.query.filter(PostReply.deleted == True, visible_to_clause(PostReply, None))
        if days > 0:
            post_replies = post_replies.filter(PostReply.posted_at > utcnow() - timedelta(days=days))
        post_replies = post_replies.order_by(desc(PostReply.posted_at))

    posts, post_replies = without_local_only(posts, Post), without_local_only(post_replies, PostReply)   # F6
    posts = posts.filter(scope.community_clause(Post.community_id))
    post_replies = post_replies.filter(scope.community_clause(PostReply.community_id))
    if posts_replies == 'posts':
        post_replies = post_replies.filter(False)
    elif posts_replies == 'replies':
        posts = posts.filter(False)

    posts = posts.paginate(page=page, per_page=100, error_out=False)
    post_replies = post_replies.paginate(page=replies_page, per_page=100, error_out=False)

    next_url = url_for('admin.admin_content', page=posts.next_num, replies_page=replies_page,
                       posts_replies=posts_replies, show=show, days=days) if posts.has_next else None
    prev_url = url_for('admin.admin_content', page=posts.prev_num, replies_page=replies_page,
                       posts_replies=posts_replies, show=show, days=days) if posts.has_prev and page != 1 else None
    next_url_replies = url_for('admin.admin_content', replies_page=post_replies.next_num, page=page,
                               posts_replies=posts_replies, show=show, days=days) if post_replies.has_next else None
    prev_url_replies = url_for('admin.admin_content', replies_page=post_replies.prev_num, page=page,
                               posts_replies=posts_replies, show=show,
                               days=days) if post_replies.has_prev and replies_page != 1 else None

    return render_template('admin/content.html', title=title,
                           next_url=next_url, prev_url=prev_url,
                           next_url_replies=next_url_replies, prev_url_replies=prev_url_replies,
                           posts=posts, post_replies=post_replies,
                           user_notes=user_notes(current_user.get_id()),
                           posts_replies=posts_replies, show=show, days=days,
                           reported_posts=reported_posts(current_user.get_id()),
                           moderated_community_ids=moderating_communities_ids(current_user.get_id()),
                           roles_with=roles_with('administer communities pages'),
                           admin_ids=g.admin_ids
                           )


@bp.route('/approve_registrations', methods=['GET'])
@login_required
@permission_held_anywhere('approve registrations')
def admin_approve_registrations():
    scope = scope_for('approve registrations')
    if current_app.config['FLAG_THROWAWAY_EMAILS'] and os.path.isfile('app/static/tmp/disposable_domains.txt'):
        with open('app/static/tmp/disposable_domains.txt', 'r', encoding='utf-8') as f:
            disposable_domains = [line.rstrip('\n') for line in f]
    else:
        disposable_domains = []

    # the onion's accounts are approved on the onion (follow-up F6)
    registrations = without_local_only_actors(UserRegistration.query.join(User, User.id == UserRegistration.user_id)
                                              .filter(scope.clause(User.site_domain_id)), User)
    recently_approved = registrations.filter(UserRegistration.status == 1).order_by(
        desc(UserRegistration.approved_at)).limit(30)
    registrations = pending_registrations(scope).all()   # what the admin home page counts (D21)
    return render_template('admin/approve_registrations.html',
                           registrations=registrations, disposable_domains=disposable_domains,
                           recently_approved=recently_approved,
                           roles_with=roles_with('approve registrations'),
                           admin_ids=g.admin_ids
                           )


@bp.route('/approve_registrations/<int:user_id>/approve', methods=['POST'])
@login_required
@permission_held_anywhere('approve registrations')
def admin_approve_registrations_approve(user_id):
    user = db.session.get(User, user_id) or abort(404)
    if not user_access('approve registrations', current_user.get_id(), on=user):   # the application's domain (RB13)
        return redirect(url_for('auth.permission_denied'))
    if approve_registration(user, current_user):
        flash(_('Registration approved.'))

    return redirect(url_for('admin.admin_approve_registrations'))


@bp.route('/approve_registrations/<int:user_id>/deny', methods=['POST'])
@login_required
@permission_held_anywhere('approve registrations')
def admin_approve_registrations_denied(user_id):
    user = db.session.get(User, user_id) or abort(404)
    if not user_access('approve registrations', current_user.get_id(), on=user):   # the application's domain (RB13)
        return redirect(url_for('auth.permission_denied'))
    if deny_registration(user, current_user):
        flash(_('Registration denied. User removed from the database.'))

    return redirect(url_for('admin.admin_approve_registrations'))


@bp.route('/user/<int:user_id>/edit', methods=['GET', 'POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_user_edit(user_id):
    form = EditUserForm()
    user = db.session.get(User, user_id) or abort(404)
    if not may_act_on_user(current_user, user, 'administer all users'):   # RB6, and only an Admin edits an Admin
        return redirect(url_for('auth.permission_denied'))
    if user.is_local() and get_setting('ban_posts', False):
        form.ban_posts.label = Label("ban_posts", _("Manually approve posts"))
    if form.validate_on_submit():
        user.bot = form.bot.data
        user.bot_override = form.bot_override.data
        user.reposter = form.reposter.data
        user.reposter_override = form.reposter_override.data
        user.suppress_crossposts = form.suppress_crossposts.data
        # `banned` is shown read-only: banning here skipped the ban flow's reason, modlog entry and federation
        user.ban_posts = form.ban_posts.data
        user.ban_comments = form.ban_comments.data
        user.ban_votes = form.ban_votes.data
        for change, wanted in ((account_state.set_login_disabled, form.login_disabled.data),
                               (account_state.set_sensitized, form.sensitized.data)):
            try:   # each is logged, and refused for oneself, the first account, and a remote login
                change(current_user, user, bool(wanted))
            except account_state.StateRefused as why:
                flash(str(why), 'warning')
        user.hide_nsfw = form.hide_nsfw.data
        user.hide_nsfl = form.hide_nsfl.data
        user.can_send_pm = form.can_send_pm.data
        user.admin_note = form.admin_note.data
        try:   # Pixelfed's users/action verify_email and PeerTube's user edit too
            shared_admin.set_verified(user, form.verified.data)
        except shared_admin.VerifyRefused as why:
            flash(str(why), 'warning')
        if form.remove_avatar.data and user.avatar_id:
            file = db.session.get(File, user.avatar_id)
            file.delete_from_disk(purge=True)   # an admin purge
            user.avatar_id = None
            db.session.delete(file)

        if form.remove_banner.data and user.cover_id:
            file = db.session.get(File, user.cover_id)
            file.delete_from_disk(purge=True)
            user.cover_id = None
            db.session.delete(file)

        # Grants are changed in the Roles panel below the form (app/admin/roles_routes.py), Admin's alone (RB5).
        db.session.commit()
        cache.delete_memoized(low_value_reposters)
        set_setting('admin_ids', None)   # a ban takes an admin off the list: the next request reads it afresh

        flash(_('Saved'))
        return redirect(url_for('admin.admin_users', local_remote='local' if user.is_local() else 'remote'))
    elif request.method == 'GET':
        # `elif request.method == 'GET'`, not `else`. As an `else` this arm also
        # ran for a POST the form REFUSED, overwriting the submission from the
        # database -- so an admin whose role selection was rejected got their
        # typed admin_note and their Banned tick silently replaced by the
        # stored values, on a page that looked as though they had entered
        # nothing. Measured: errors {'role': ['Not a valid choice.']} with
        # admin_note redisplayed as 'the stored note'.
        if not user.is_local():
            flash(_('This is a remote user - most settings here will be regularly overwritten with data from the original server.'), 'warning')
        form.bot.data = user.bot
        form.bot_override.data = user.bot_override
        form.reposter.data = user.reposter
        form.reposter_override.data = user.reposter_override
        form.suppress_crossposts.data = user.suppress_crossposts
        form.verified.data = user.verified
        form.banned.data = user.banned
        form.ban_posts.data = user.ban_posts
        form.ban_comments.data = user.ban_comments
        form.ban_votes.data = user.ban_votes
        form.login_disabled.data = user.login_disabled
        form.sensitized.data = user.sensitized
        form.hide_nsfw.data = user.hide_nsfw
        form.hide_nsfl.data = user.hide_nsfl
        form.can_send_pm.data = user.can_send_pm
        form.admin_note.data = user.admin_note

    complimentary = user.is_local() and user_access('manage monetization', current_user.get_id())
    return render_template('admin/edit_user.html', title=_('Edit user'), form=form, user=user,
                           warn_form=WarnUserForm(), warnings=account_state.warnings_of(user).limit(50).all(),
                           roles_with=roles_with('administer all users'), **user_grants_panel(user),
                           complimentary_form=ComplimentaryForm() if complimentary else None,
                           complimentary=complimentary_of(user) if complimentary else None,
                           paid_plans=paid_plans(user) if complimentary else None,
                           end_refunded_form=EndRefundedForm() if complimentary else None)


@bp.route('/user/<int:user_id>/warn', methods=['POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_user_warn(user_id):
    """A warning to the account, kept with the others its edit page lists (app.shared.account_state)."""
    user = db.session.get(User, user_id) or abort(404)
    if not may_act_on_user(current_user, user, 'administer all users'):
        return redirect(url_for('auth.permission_denied'))
    form = WarnUserForm()
    if form.validate_on_submit():
        try:
            account_state.warn(current_user, user, 'none', form.text.data)
            flash(_('Warning sent.'))
        except account_state.StateRefused as why:
            flash(str(why), 'error')
    else:
        flash(_('A warning needs words.'), 'error')
    return redirect(url_for('admin.admin_user_edit', user_id=user.id))


@bp.route('/user/<int:user_id>/resend_email', methods=['POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_user_resend_email(user_id):
    is_htmx = request.headers.get('HX-Request') == 'true'
    if not is_htmx:
        abort(400)
    
    user = db.session.get(User, user_id) or abort(404)
    if not user_access('administer all users', current_user.get_id(), on=user):
        return redirect(url_for('auth.permission_denied'))
    
    # Create verification token if it doesn't exist already or else verification is impossible
    if not user.verification_token:
        user.verification_token = random_token(16)
        db.session.commit()

    try:
        send_email_verification(user)   # renders under the user's home domain
        message = _("Verification email sent!")
    except Exception:
        # The exception text is LOGGED, not returned. str(e) on a mail failure
        # names the relay, the credentials in use or the recipient's provider,
        # and this response goes straight into the page. Concatenating onto a
        # translated string was also D815's shape -- the catalogue was asked
        # for a string ending in a stack of server detail.
        current_app.logger.exception('resend of verification email to user %s failed',
                                     user.id)
        message = _("Problem sending email - see the server log for details.")
    
    return message


@bp.route('/users/add', methods=['GET', 'POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_users_add():
    creatable = creatable_domains()   # RB13
    if not creatable:
        return redirect(url_for('auth.permission_denied'))
    form = AddUserForm()
    # A scoped holder's choices are their domains alone, so the form refuses any other. An instance-wide holder may use all.
    if domains_for('administer all users', current_user.get_id()) is not None:
        form.site_domain.choices = select_choices([(row.id, row.domain) for row in creatable])
    user = User()
    if form.validate_on_submit():
        grants = [db.session.get(Role, role_id) for role_id in form.grants.data or []]
        if grants and not current_user.is_admin():
            abort(403)   # RB5: only an admin grants roles
        shared_admin.fill_new_account(user, form)
        # No "remove the old avatar/cover" blocks here, unlike admin_user_edit:
        # `user` is the User() built at the top of this function, so avatar_id
        # and cover_id are always None and the ten lines that used to stand
        # here could never run.
        profile_file = request.files.get('profile_file')
        if profile_file and profile_file.filename != '':
            file = save_icon_file(profile_file, 'users')
            if file:
                user.avatar = file
        banner_file = request.files.get('banner_file')
        if banner_file and banner_file.filename != '':
            # A banner save_banner_file refuses is its 400, and the account is never made: the avatar already
            # stored for it, every size and locally or in S3, is deleted again, as nothing will ever refer to it.
            try:
                file = save_banner_file(banner_file, 'users')
            except Exception:
                if user.avatar:
                    user.avatar.delete_from_disk(purge_cdn=False)
                raise
            if file:
                user.cover = file
        shared_admin.save_new_account(user, form)
        for role in grants:   # each one of the form's choices, so a role that exists
            grant_role(current_user, user, role)

        flash(_('User added'))
        return redirect(url_for('admin.admin_users', local_remote='local'))

    return render_template('admin/add_user.html', title=_('Add user'), form=form, user=user,
                           roles_with=roles_with('administer all users'))


@bp.route('/user/<int:user_id>/delete', methods=['POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_user_delete(user_id):
    if user_id == 1:
        flash(_('This user cannot be deleted.'))
        return redirect(referrer())
    user = db.session.get(User, user_id) or abort(404)
    if not may_act_on_user(current_user, user, 'administer all users'):   # RB6, and only an Admin deletes an Admin
        return redirect(url_for('auth.permission_denied'))

    delete_user_account(user)

    # The deletion itself runs in the background; until it finishes the account is hidden by the ban above
    flash(_('The account is hidden and is being deleted in the background.'))
    return redirect(referrer())


def delete_user_account(user: User, actor: User | None = None) -> None:
    """Hide `user` at once and delete the account in the background, as `actor` (by default `current_user`; Lemmy's
    purge names the admin by token). Not user 1; the caller checks may_act_on_user."""
    actor_id = current_user.id if actor is None else actor.id
    user.banned = True  # Unsubscribing everyone could take a long time so until that is completed hide this user from the UI by banning it.
    user.last_active = utcnow()
    user.deleted_by = actor_id
    db.session.commit()

    if current_app.debug:
        admin_user_delete_task(user.id, actor_id)
    else:
        admin_user_delete_task.delay(user.id, actor_id)


@celery.task
def admin_user_delete_task(user_id, current_user_id):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                user: User = session.get(User, user_id)
                current_usr = session.get(User, current_user_id)
                if user:
                    # The modlog entry is written for EVERY branch, and it is
                    # written before the row is destroyed so display_name() and
                    # link() still have something to read. It used to be in the
                    # remote branch alone, so deleting one of this instance's
                    # own accounts -- the case an audit trail exists for --
                    # left no trace anywhere.
                    add_to_modlog('delete_user', actor=current_usr, target_user=user,
                                  link_text=user.display_name(), link=user.link())

                    if user.is_local():
                        if user.private_key is not None:  # They have a private key once the registration is fully completed
                            unsubscribe_from_everything_then_delete(user.id)
                        else:  # Non-finalized users can just be deleted as they will not have been federated anywhere.
                            user.delete_dependencies()
                            db.session.execute(text('UPDATE "user" SET deleted = true, banned = true WHERE id = :user_id'),
                                               {'user_id': user.id})
                            db.session.commit()
                    else:
                        user.delete_dependencies()
                        db.session.execute(text('UPDATE "user" SET deleted = true, banned = true WHERE id = :user_id'), {'user_id': user.id})
                        db.session.commit()

        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


# The queue's status filter: which states each choice shows. Open, the default, is what the queue always showed.
REPORTS_PER_PAGE = 50


@bp.route('/user/<int:user_id>/reset_password', methods=['POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_user_reset_password(user_id):
    user = db.session.get(User, user_id) or abort(404)
    if not may_act_on_user(current_user, user, 'administer all users'):   # RB6, as editing the account is
        return redirect(url_for('auth.permission_denied'))
    if user.is_local():
        with home_storefront(user):   # the link lands on the domain the account logs in on (spec 3.2)
            link = url_for('auth.reset_password', token=user.get_reset_password_token(1200), _external=True)
        flash(Markup(_('Provide this link so they can reset their password, or log out and use it for them. It is valid for 20 minutes:<br>%(link)s',
                       link=escape(link))))
    else:
        flash(_('Can only reset passwords of local users.'), 'error')
    return redirect(url_for('admin.admin_user_edit', user_id=user.id))


@bp.route('/reports', methods=['GET'])
@login_required
@permission_held_anywhere('administer all users')
def admin_reports():
    scope = scope_for('administer all users')
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '')
    local_remote = request.args.get('local_remote', '')
    if local_remote not in ('local', 'remote'):
        local_remote = ''
    status = request.args.get('status', 'open')
    deleted_shown = may_delete_report(current_user)   # the evidence of deleted reports, to an instance-wide holder
    if status not in REPORT_STATUS_FILTERS and not (status == 'deleted' and deleted_shown):
        status = 'open'
    sort = 'oldest' if request.args.get('sort') == 'oldest' else 'newest'
    report_types = request.args.getlist('report_types',  type=int)  # Extract multiple values
    
    if len(report_types) == 0:
        report_types = [-1]
    
    if status == 'deleted':
        reports = Report.query.execution_options(include_deleted_reports=True) \
            .filter(Report.deleted_at.isnot(None), scope.report_clause())
    else:
        reports = Report.query.filter(Report.status.in_(REPORT_STATUS_FILTERS[status]), scope.report_clause())
    # D1384. `search` was read from the query string and passed to the template --
    # which renders `<input type="search" name="search" value="{{ search }}">` --
    # and never used in the query. An admin typed a term, the page reloaded with
    # the box still filled, and nothing was filtered. Six sibling listings in this
    # file implement the same parameter with `ilike` (communities four times,
    # users, instances); this one only looked as though it did.
    #
    # `reasons` and `description` are the report's own text, which is what the box
    # sits above. The suspect's name is not searched here: it lives on five
    # different relationships depending on `Report.type`, and joining all of them
    # is a different feature rather than this control's missing half.
    if search:
        reports = reports.filter(or_(Report.reasons.ilike(f"%{search}%"),
                                     Report.description.ilike(f"%{search}%")))
    if local_remote == 'local':
        reports = reports.filter(Report.source_instance_id.in_(hosted_instance_ids()))
    if local_remote == 'remote':
        reports = reports.filter(Report.source_instance_id.not_in(hosted_instance_ids()))
    if len(report_types) > 0 and -1 not in report_types:
        reports = reports.filter(Report.type.in_(report_types))
    # Oldest first is how a backlog is worked through; the id breaks ties between reports made in the same instant
    order = (Report.created_at, Report.id) if sort == 'oldest' else (desc(Report.created_at), desc(Report.id))
    reports = reports.order_by(*order).paginate(page=page, per_page=REPORTS_PER_PAGE, error_out=False)

    # The page links keep every filter, or the next page would show the whole queue again
    filters = {name: value for name, value in (('search', search), ('local_remote', local_remote)) if value}
    if status != 'open':
        filters['status'] = status
    if sort != 'newest':
        filters['sort'] = sort
    if -1 not in report_types:
        filters['report_types'] = report_types
    next_url = url_for('admin.admin_reports', page=reports.next_num, **filters) if reports.has_next else None
    prev_url = url_for('admin.admin_reports', page=reports.prev_num, **filters) \
        if reports.has_prev and page != 1 else None

    return render_template('admin/reports.html', title=_('Reports'), next_url=next_url, prev_url=prev_url,
                           reports=reports, local_remote=local_remote, search=search, report_types=report_types,
                           report_types_list=ReportTypes.get_choices(), status=status, sort=sort,
                           open_states=REPORT_STATUS_FILTERS['open'],
                           report_assignees=_assignee_names(reports.items), deleted_shown=deleted_shown,
                           roles_with=roles_with('administer all users'))


def _assignee_names(reports) -> dict:
    """The display names of the admins these reports are assigned to, by id, none hidden here."""
    ids = {report.assigned_account_id for report in reports if report.assigned_account_id}
    people = without_local_only_actors(User.query.filter(User.id.in_(ids)), User, True).all() if ids else []
    return {person.id: person.display_name() for person in people}


def _open_report_in_scope(report_id: int, scope) -> Report:
    """The open report `report_id`, if it is about something within `scope`; otherwise a 404, which also answers a
    report another admin has just closed."""
    report = Report.query.filter(Report.id == report_id, Report.status.in_(REPORT_STATUS_FILTERS['open']),
                                 scope.report_clause()).first()
    if report is None:
        abort(404)
    if report_admin_refusal(current_user, report) is not None:   # oneself, or an account above them (RB6)
        abort(403)
    return report


# The admin queue only listed reports: closing one meant finding its community's moderation page, and a report
# about an account or a chat has no community at all. These two act from the queue itself, with the same effects as
# the community queue's (app/shared/report.py). POST only: login_required checks CSRF on a POST.
@bp.route('/report/<int:report_id>/resolve', methods=['POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_report_resolve(report_id):
    report = _open_report_in_scope(report_id, scope_for('administer all users'))
    resolve_report(report, also_resolve_others=request.form.get('also_resolve_others') == '1', actor=current_user)
    flash(_('Report resolved.'))
    return redirect(referrer(url_for('admin.admin_reports')))


@bp.route('/report/<int:report_id>/ignore', methods=['POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_report_ignore(report_id):
    report = _open_report_in_scope(report_id, scope_for('administer all users'))
    ignore_report(report, current_user)
    flash(_('Report ignored. New reports about the same thing will be ignored too.'))
    return redirect(referrer(url_for('admin.admin_reports')))


@bp.route('/sign_up_blocks', methods=['GET', 'POST'])
@login_required
@permission_required(sign_up_blocks.PERMISSION)
def admin_sign_up_blocks():
    """The IP addresses, e-mail domains and e-mail addresses refused at sign-up and sign-in
    (app.shared.sign_up_blocks), which Mastodon's admin API also manages."""
    # three forms on one page: the app's CSRF check reads the one unprefixed token each sends, not a form's own
    forms = {'ip': IpBlockForm(prefix='ip', meta={'csrf': False}),
             'domain': EmailDomainBlockForm(prefix='domain', meta={'csrf': False}),
             'email': EmailBlockForm(prefix='email', meta={'csrf': False})}
    if request.method == 'POST':
        kind = request.form.get('kind')
        form = forms.get(kind)
        if form is None or not form.validate_on_submit():
            flash(_('Nothing was blocked: fill in the form.'), 'error')
        else:
            try:
                if kind == 'ip':
                    sign_up_blocks.add_ip_block(current_user, form.ip.data, form.comment.data, own_ip=ip_address())
                elif kind == 'domain':
                    sign_up_blocks.add_email_domain_block(current_user, form.domain.data)
                else:
                    sign_up_blocks.add_email_block(current_user, email=form.email.data)
                flash(_('Blocked.'))
            except sign_up_blocks.BlockRefused as why:
                flash(str(why), 'error')
        return redirect(url_for('admin.admin_sign_up_blocks'))
    return render_template('admin/sign_up_blocks.html', title=_('Sign-up blocks'), forms=forms,
                           ip_blocks=IpBan.query.order_by(IpBan.id.desc()).limit(500).all(),
                           domain_blocks=EmailDomainBlock.query.order_by(EmailDomainBlock.domain).all(),
                           email_blocks=CanonicalEmailBlock.query.order_by(CanonicalEmailBlock.id.desc()).limit(500).all())


@bp.route('/sign_up_blocks/<any(ip, domain, email):kind>/<int:block_id>/delete', methods=['POST'])
@login_required
@permission_required(sign_up_blocks.PERMISSION)
def admin_sign_up_block_delete(kind, block_id):
    model, remove = {'ip': (IpBan, sign_up_blocks.remove_ip_block),
                     'domain': (EmailDomainBlock, sign_up_blocks.remove_email_domain_block),
                     'email': (CanonicalEmailBlock, sign_up_blocks.remove_email_block)}[kind]
    row = db.session.get(model, block_id) or abort(404)
    try:
        remove(current_user, row)
        flash(_('Unblocked.'))
    except sign_up_blocks.BlockRefused as why:   # an IP ban a user ban made
        flash(str(why), 'error')
    return redirect(url_for('admin.admin_sign_up_blocks'))


def _report_in_scope(report_id: int, scope, states) -> Report:
    report = Report.query.filter(Report.id == report_id, Report.status.in_(states), scope.report_clause()).first()
    if report is None:
        abort(404)
    if report_admin_refusal(current_user, report) is not None:   # oneself, or an account above them (RB6)
        abort(403)
    return report


@bp.route('/report/<int:report_id>/reopen', methods=['POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_report_reopen(report_id):
    """A resolved or ignored report back in the open queue (app.shared.report.reopen_report)."""
    report = _report_in_scope(report_id, scope_for('administer all users'),
                              REPORT_STATUS_FILTERS['resolved'] + REPORT_STATUS_FILTERS['ignored'])
    reopen_report(report, current_user)
    flash(_('Report reopened.'))
    return redirect(referrer(url_for('admin.admin_reports')))


@bp.route('/report/<int:report_id>/delete', methods=['POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_report_delete(report_id):
    """A report taken out of the queue and kept as evidence (app.shared.report.delete_report), by an instance-wide
    holder of the page's permission."""
    if not may_delete_report(current_user):
        abort(403)
    report = _report_in_scope(report_id, scope_for('administer all users'),
                              REPORT_STATUS_FILTERS['open'] + REPORT_STATUS_FILTERS['resolved']
                              + REPORT_STATUS_FILTERS['ignored'])
    delete_report(report, current_user)
    flash(_('Report deleted.'))
    return redirect(referrer(url_for('admin.admin_reports')))


@bp.route('/report/<int:report_id>/<any(assign, unassign):change>', methods=['POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_report_assign(report_id, change):
    """Take a report on, or give it up (app.shared.report.assign_report)."""
    report = _report_in_scope(report_id, scope_for('administer all users'),
                              REPORT_STATUS_FILTERS['open'] + REPORT_STATUS_FILTERS['resolved']
                              + REPORT_STATUS_FILTERS['ignored'])
    assign_report(report, current_user, current_user if change == 'assign' else None)
    return redirect(referrer(url_for('admin.admin_reports')))


@bp.route('/instances', methods=['GET', 'POST'])
@login_required
@permission_required('change instance settings')
def admin_instances():
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '')
    filter = request.args.get('filter', '')
    sort_by = request.args.get('sort_by', 'domain ASC')
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'

    # off its own domain a local-only domain's row is invisible, to admins too (F6), as the admin APIs list them
    instances = Instance.query.filter(Instance.id.not_in(hidden_instance_ids()))

    if search:
        instances = instances.filter(Instance.domain.ilike(f"%{search}%"))
    title = 'Instances'
    if filter:
        if filter == 'trusted':
            instances = instances.filter(Instance.trusted == True)
            title = 'Trusted instances'
        elif filter == 'silenced':
            instances = instances.filter(Instance.silenced == True)
            title = 'Silenced instances'
        elif filter == 'online':
            instances = instances.filter(Instance.dormant == False, Instance.gone_forever == False)
            title = 'Online instances'
        elif filter == 'dormant':
            instances = instances.filter(Instance.dormant == True, Instance.gone_forever == False)
            title = 'Dormant instances'
        elif filter == 'gone_forever':
            instances = instances.filter(Instance.gone_forever == True)
            title = 'Gone forever instances'
        elif filter == 'liability':
            instances = instances.filter(Instance.liability == True)
            title = 'Liabilities'
        elif filter == 'blocked':
            instances = instances.join(BannedInstances, BannedInstances.domain == Instance.domain)

    instances = instances.order_by(safe_order_by(sort_by, Instance, {'domain', 'software', 'version',
                                                                     'trusted', 'last_seen', 'last_successful_send',
                                                                     'failures', 'gone_forever', 'dormant'}))
    instances = instances.paginate(page=page, per_page=50, error_out=False)
    next_url = url_for('admin.admin_instances', page=instances.next_num, search=search, filter=filter,
                       sort_by=sort_by) if instances.has_next else None
    prev_url = url_for('admin.admin_instances', page=instances.prev_num, search=search, filter=filter,
                       sort_by=sort_by) if instances.has_prev and page != 1 else None

    return render_template('admin/instances.html', instances=instances,
                           title=_(title), search=search, filter=filter, sort_by=sort_by,
                           next_url=next_url, prev_url=prev_url,
                           low_bandwidth=low_bandwidth,
                           roles_with=roles_with('change instance settings'))


@bp.route('/instance/<int:instance_id>/edit', methods=['GET', 'POST'])
@login_required
@permission_required('manage remote instances')
def admin_instance_edit(instance_id):
    form = EditInstanceForm()
    instance = db.session.get(Instance, instance_id) or abort(404)
    if instance.software != 'piefed':
        del form.hide
    if form.validate_on_submit():
        before = row_snapshot(instance)
        shared_admin.set_instance_silenced(instance, form.silenced.data, form.trusted.data)   # Pixelfed's too
        instance.dormant = form.dormant.data
        instance.gone_forever = form.gone_forever.data
        instance.trusted = form.trusted.data
        instance.posting_warning = sanitise_posting_warning(form.posting_warning.data)  # D1377
        instance.popular = form.popular.data
        instance.admin_note = form.admin_note.data
        if instance_id not in hosted_instance_ids():   # nothing is ever delivered to a domain of our own
            instance.inbox = form.inbox.data

        if instance.software == 'piefed':
            db.session.execute(text('UPDATE "instance_chooser" SET hide = :hide WHERE domain = :domain'),
                               {'hide': form.hide.data, 'domain': instance.domain})

        db.session.commit()

        cache.delete_memoized(trusted_instance_ids)
        changes = row_changes(before, instance)
        if changes:
            add_to_modlog('edit_instance', actor=current_user, reason='; '.join(changes),
                          link=f'admin/instance/{instance.id}/edit', link_text=instance.domain)

        flash(_('Saved'))
        return redirect(url_for('admin.admin_instances'))
    else:
        form.dormant.data = instance.dormant
        form.gone_forever.data = instance.gone_forever
        form.trusted.data = instance.trusted
        form.silenced.data = instance.silenced
        form.posting_warning.data = instance.posting_warning
        form.popular.data = instance.popular
        form.admin_note.data = instance.admin_note
        form.inbox.data = instance.inbox
        if instance.software == 'piefed':
            hide = db.session.execute(text('SELECT hide FROM "instance_chooser" WHERE domain = :domain'),
                                      {'domain': instance.domain}).scalar_one_or_none()
            form.hide.data = hide

    return render_template('admin/edit_instance.html', title=_('Edit instance'), form=form, instance=instance,
                           roles_with=roles_with('manage remote instances'))


@bp.route('/instance/<int:instance_id>/contact', methods=['GET', 'POST'])
@login_required
@permission_required('manage remote instances')
def admin_instance_contact(instance_id):
    form = ContactInstanceForm()
    instance = db.session.get(Instance, instance_id) or abort(404)
    admins = User.query.join(InstanceRole, InstanceRole.user_id == User.id).\
        filter(InstanceRole.instance_id == instance_id, InstanceRole.role == 'admin').\
        order_by(desc(User.last_seen))
    form.admin.choices = select_choices([(admin.id, admin.display_name()) for admin in admins.all()])
    if form.validate_on_submit():
        recipient = db.session.get(User, form.admin.data)
        conversation = None
        existing_conversation = Conversation.find_existing_conversation(recipient=recipient, sender=current_user)
        if existing_conversation:
            members = list(db.session.execute(text(
                "SELECT user_id FROM conversation_member WHERE joined = :state AND conversation_id = :conversation_id"),
                                         {"state": True, "conversation_id": existing_conversation.id}).scalars())
            if current_user.id in members and recipient.id in members:
                conversation = existing_conversation
        if conversation is None:
            conversation = Conversation(user_id=current_user.id)
            conversation.members.append(recipient)
            conversation.members.append(current_user)
            db.session.add(conversation)
            db.session.commit()
        flash(_('Message sent.'))
        send_message(form.message.data, conversation.id)
        return redirect(url_for('chat.chat_home', conversation_id=conversation.id, _anchor='message'))
    return render_template('admin/instance_contact.html', title=_('Contact instance admins on %(instance_name)s', instance_name=instance.domain),
                           form=form, instance=instance,
                           roles_with=roles_with('manage remote instances'))


@bp.route('/instance/create_offline', methods=['GET', 'POST'])
@login_required
@permission_required('manage remote instances')
def admin_instance_create_offline():
    form = CreateOfflineInstanceForm()
    if form.validate_on_submit():
        domain = form.domain.data.strip().lower()
        new_instance = Instance(domain=domain,
                                inbox=f"https://{domain}/inbox",
                                created_at=utcnow(),
                                gone_forever=True)
        try:
            db.session.add(new_instance)
            db.session.commit()
            flash(_("Saved"))
        except Exception:
            # D1320. Without the rollback the session stays in the failed state
            # -- `PendingRollbackError` for anything that touches the database
            # after this point in the request -- and the commonest way in is the
            # domain already being here.
            db.session.rollback()
            flash(_("Problem adding instance to database"))
            
        return redirect(url_for("admin.admin_instances"))
    
    return render_template("admin/create_offline_instance.html", form=form,
                           roles_with=roles_with('manage remote instances'))


@bp.route('/community/<int:community_id>/move/<int:new_owner>', methods=['GET', 'POST'])
@login_required
@permission_required('change instance settings')
def admin_community_move(community_id, new_owner):
    community = db.session.get(Community, community_id) or abort(404)
    new_owner_user = db.session.get(User, new_owner) or abort(404)
    form = MoveCommunityForm()

    form.new_owner.label.text = _('Set community owner to %(user_name)s', user_name=new_owner_user.link())

    # Spec 3.4, as add_mod_to_community: the moved community federates, and a local-only account cannot own one
    owner_refused = form.is_submitted() and form.new_owner.data and user_local_only(new_owner_user)
    if owner_refused:
        flash(_('That account is not visible to other servers, so it cannot own a community they follow.'), 'error')

    if not owner_refused and form.validate_on_submit():
        form.new_url.data = slugify(form.new_url.data, separator='_').lower()
        old_name = community.link()
        community.ap_id = None
        private_key, public_key = RsaKeys.generate_keypair()
        community.name = form.new_url.data.lower()
        community.private_key = private_key
        community.public_key = public_key
        # A moved community is the primary domain's: MoveCommunityForm checked its url there
        home = primary_domain()
        base = f"{domain_base_url(home)}/c/{form.new_url.data}"
        community.ap_profile_id = base
        community.ap_public_url = base
        community.ap_followers_url = base + '/followers'
        community.ap_featured_url = base + '/featured'
        community.ap_moderators_url = base + '/moderators'
        community.ap_domain = domain_authority(home)
        community.instance_id = instance_id_of(home)
        community.site_domain_id = home.id

        if form.new_owner.data:
            community.user_id = new_owner_user.id
        db.session.commit()
        # D1318. This read `is_owner=new_owner_user.id` -- a user id into a
        # Boolean column -- which SQLAlchemy refuses with `StatementError:
        # (builtins.ValueError) Value 6 is not None, True, or False`. The bare
        # `except` then swallowed it, so EVERY move left the new owner without a
        # `community_member` row: `Community.moderators()` and
        # `moderating_communities` both read that table, so the person the
        # community was moved to could not moderate it. An owner elsewhere in
        # the codebase is always `is_moderator=True, is_owner=True`, and a
        # caller who is already a member is promoted rather than inserted twice.
        if form.new_owner.data:
            membership = CommunityMember.query.filter_by(
                user_id=new_owner_user.id, community_id=community.id).first()
            if membership is None:
                membership = CommunityMember(user_id=new_owner_user.id,
                                             community_id=community.id)
                db.session.add(membership)
            membership.is_moderator = True
            membership.is_owner = True
            membership.is_banned = False
            db.session.commit()

        cache.delete_memoized(community_membership, new_owner_user, community)
        cache.delete_memoized(joined_communities, new_owner_user.id)
        cache.delete_memoized(moderating_communities, new_owner_user.id)

        if current_app.debug:
            move_community_images_to_here(community.id)
        else:
            move_community_images_to_here.delay(community.id)

        new_url = f'{storefront_url()}/c/{community.link()}'
        flash(_('%(community_name)s is now %(new_url)s. Contact the initiator of this request to let them know.',
                community_name=old_name, new_url=new_url))

        flash(_('Ensure this community has the right moderators.'))
        return redirect(url_for('community.community_mod_list', community_id=community.id))

    form.new_url.data = community.name

    return render_template('admin/community_move.html', title=_('Move community'), form=form, community=community,
                           roles_with=roles_with('change instance settings'))


@bp.route('/blocked_images', methods=['GET'])
@login_required
@permission_required('manage blocklists')
def admin_blocked_images():
    low_bandwidth = request.cookies.get('low_bandwidth', '0') == '1'
    blocked_images = BlockedImage.query.order_by(desc(BlockedImage.id)).all()
    return render_template('admin/blocked_images.html', blocked_images=blocked_images,
                           title=_('Blocked images'),
                           low_bandwidth=low_bandwidth,
                           roles_with=roles_with('manage blocklists'))


@bp.route('/blocked_image/<int:image_id>/edit', methods=['GET', 'POST'])
@login_required
@permission_required('manage blocklists')
def admin_blocked_image_edit(image_id):
    form = EditBlockedImageForm()
    image = db.session.get(BlockedImage, image_id) or abort(404)
    if form.validate_on_submit():
        image.hash = form.hash.data
        image.file_name = form.file_name.data
        image.note = form.note.data
        db.session.commit()

        flash(_('Saved'))
        return redirect(url_for('admin.admin_blocked_images'))
    else:
        form.hash.data = image.hash
        form.file_name.data = image.file_name
        form.note.data = image.note

    return render_template('admin/edit_blocked_image.html', title=_('Edit blocked image'), form=form,
                           blocked_image=image, roles_with=roles_with('manage blocklists'))


@bp.route('/blocked_image/add', methods=['GET', 'POST'])
@login_required
@permission_required('manage blocklists')
def admin_blocked_image_add():
    form = AddBlockedImageForm()
    if form.validate_on_submit():
        if form.url.data:
            hash = retrieve_image_hash(form.url.data)
            file_name = str(furl(form.url.data).path).split('/')
            file_name = file_name[-1]
        else:
            hash = form.hash.data
            file_name = form.file_name.data
        image = BlockedImage(hash=hash, file_name=file_name, note=form.note.data)
        db.session.add(image)
        db.session.commit()

        flash(_('Saved'))
        return redirect(url_for('admin.admin_blocked_image_purge_posts'))

    flash(_('Provide the url of an image or the hash (and file name) of it, but not both.'))

    return render_template('admin/edit_blocked_image.html', title=_('Add blocked image'), form=form,
                           roles_with=roles_with('manage blocklists'))


@bp.route('/block_image_purge_posts', methods=['GET', 'POST'])
@login_required
@permission_required('manage blocklists')
def admin_blocked_image_purge_posts():
    form = FlaskForm()
    if request.method == 'POST':
        post_ids = request.form.getlist('post_ids')

        task_selector('delete_posts_with_blocked_images', post_ids=post_ids, user_id=current_user.id,
                      send_async=not current_app.debug)

        flash(_('%(count)s posts deleted.', count=len(post_ids)))

        return redirect(url_for('admin.admin_blocked_images'))

    posts = Post.query.filter(Post.id.in_(posts_with_blocked_images()), Post.deleted == False).order_by(desc(Post.posted_at)).all()
    return render_template('post/post_block_image_purge_posts.html', posts=posts,
                           title=_('Posts containing blocked images'),
                           form=form, referrer=request.args.get('referrer'),
                           roles_with=roles_with('manage blocklists'))


@bp.route('/blocked_image/<int:image_id>/delete', methods=['POST'])
@login_required
@permission_required('manage blocklists')
def admin_blocked_image_delete(image_id):
    image = db.session.get(BlockedImage, image_id) or abort(404)

    db.session.delete(image)
    db.session.commit()

    flash(_('Blocked image deleted'))

    return redirect(url_for('admin.admin_blocked_images'))


# CMS pages
@bp.route('/pages', methods=['GET'])
@login_required
@permission_required('edit cms pages')
def admin_cms_pages():
    pages = CmsPage.query.order_by(CmsPage.created_at.desc()).all()
    return render_template('admin/cms_pages.html', pages=pages, title=_('CMS Pages'),
                           roles_with=roles_with('edit cms pages'))


@bp.route('/pages/add', methods=['GET', 'POST'])
@login_required
@permission_required('edit cms pages')
def admin_cms_page_add():
    form = CmsPageForm()
    if form.validate_on_submit():
        page = CmsPage(url=form.url.data, title=form.title.data, body=canonicalise_text(form.body.data),
                       body_html=markdown_to_html(form.body.data), last_edited_by=current_user.display_name(),
                       in_header=form.in_header.data, in_footer=form.in_footer.data,
                       show_sidebar=form.show_sidebar.data, members_only=form.members_only.data)
        db.session.add(page)
        db.session.commit()
        add_to_modlog('add_cms_page', actor=current_user, link=f'admin/pages/{page.id}/edit', link_text=page.title)
        cms_nav_links_changed()
        flash(_('Page saved.'))
        return redirect(url_for('admin.admin_cms_pages'))

    return render_template('admin/cms_page_edit.html', form=form, title=_('Add CMS Page'),
                           roles_with=roles_with('edit cms pages'))


@bp.route('/pages/<int:page_id>/edit', methods=['GET', 'POST'])
@login_required
@permission_required('edit cms pages')
def admin_cms_page_edit(page_id):
    page = db.session.get(CmsPage, page_id) or abort(404)
    form = CmsPageForm(original_page=page, obj=page)

    if form.validate_on_submit():
        before = row_snapshot(page)
        page.url = form.url.data
        page.title = form.title.data
        page.body = canonicalise_text(form.body.data)
        page.body_html = markdown_to_html(form.body.data, a_target="")
        page.last_edited_by = current_user.display_name()
        page.edited_at = utcnow()
        page.in_header = form.in_header.data
        page.in_footer = form.in_footer.data
        page.show_sidebar = form.show_sidebar.data
        page.members_only = form.members_only.data
        db.session.commit()
        changes = row_changes(before, page, ignored=('body_html', 'edited_at', 'last_edited_by'))
        if changes:
            add_to_modlog('edit_cms_page', actor=current_user, reason='; '.join(changes),
                          link=f'admin/pages/{page.id}/edit', link_text=page.title)
        cms_nav_links_changed()
        flash(_('Page saved.'))
        return redirect(url_for('admin.admin_cms_pages'))

    return render_template('admin/cms_page_edit.html', form=form, page=page, title=_('Edit page'),
                           roles_with=roles_with('edit cms pages'))


@bp.route('/pages/<int:page_id>/delete', methods=['POST'])
@login_required
@permission_required('edit cms pages')
def admin_cms_page_delete(page_id):
    page = db.session.get(CmsPage, page_id) or abort(404)
    add_to_modlog('delete_cms_page', actor=current_user, link_text=page.title, reason=page.url)
    db.session.delete(page)
    db.session.commit()
    cms_nav_links_changed()
    flash(_('Page deleted.'))
    return redirect(url_for('admin.admin_cms_pages'))


# Emoji
@bp.route('/emoji', methods=['GET'])
@login_required
@permission_required('change instance settings')
def admin_emoji():
    query = Emoji.query.order_by(Emoji.token)
    if filter := get_setting('emoji_filter', ''):
        patterns = filter.split('\n')
        conditions = [~Emoji.url.like(f'%{pattern.strip()}%') for pattern in patterns if pattern.strip()]
        if conditions:
            query = query.filter(and_(*conditions))
    emojis = query.all()
    return render_template('admin/emoji.html', emojis=emojis, title=_('Emoji'),
                           roles_with=roles_with('change instance settings'))


@bp.route('/emoji/add', methods=['GET', 'POST'])
@login_required
@permission_required('change instance settings')
def admin_emoji_add():
    form = EmojiForm()
    if form.validate_on_submit():
        save_emoji(None, form.token.data, form.url.data, form.category.data, form.aliases.data)
        flash(_('Emoji saved.'))
        return redirect(url_for('admin.admin_emoji'))

    return render_template('admin/emoji_edit.html', form=form, title=_('Add Emoji'),
                           roles_with=roles_with('change instance settings'))


@bp.route('/emoji/<int:emoji_id>/edit', methods=['GET', 'POST'])
@login_required
@permission_required('change instance settings')
def admin_emoji_edit(emoji_id):
    emoji = db.session.get(Emoji, emoji_id) or abort(404)
    form = EmojiForm(original_page=emoji, obj=emoji)

    if form.validate_on_submit():
        save_emoji(emoji, form.token.data, form.url.data, form.category.data, form.aliases.data)
        flash(_('Emoji saved.'))
        return redirect(url_for('admin.admin_emoji'))

    return render_template('admin/emoji_edit.html', form=form, page=emoji, title=_('Edit Emoji'),
                           roles_with=roles_with('change instance settings'))


@bp.route('/emoji/<int:emoji_id>/delete', methods=['POST'])
@login_required
@permission_required('change instance settings')
def admin_emoji_delete(emoji_id):
    delete_emoji(db.session.get(Emoji, emoji_id) or abort(404))
    flash(_('Emoji deleted.'))
    return redirect(url_for('admin.admin_emoji'))


@bp.route('/emoji/filter', methods=['GET', 'POST'])
@login_required
@permission_required('change instance settings')
def admin_emoji_filter():
    form = EmojiFilterForm()
    if form.validate_on_submit():
        set_setting('emoji_filter', form.filter.data)
        forget_emoji()
        flash(_('Saved'))
        return redirect(url_for('admin.admin_emoji'))

    form.filter.data = get_setting('emoji_filter', '')

    return render_template('admin/emoji_filter.html', form=form, title=_('Filter out emoji with this in their url'),
                           roles_with=roles_with('change instance settings'))


@bp.route('/masquerade/<int:user_id>')
@login_required
@permission_required('masquerade')
def masquerade(user_id):
    user = db.session.get(User, user_id)
    if user is not None and user.is_local():
        # D942: an admin-only audit record, written before the session changes hands
        add_to_modlog('masquerade', actor=current_user, target_user=user,
                      link_text=user.display_name(), link=user.link())
        login_user(user, False)
        return redirect('/')
    return ''


@bp.route('/perf_test', methods=['POST'])
@login_required
@permission_required('change instance settings')
def perf_test():

    # R237: a bounded run -- 1,000,000 iterations unless ?n= asks for fewer; never more
    N = min(max(request.args.get('n', 1_000_000, type=int), 1), 1_000_000)

    start = time.perf_counter()

    x = 0
    for i in range(N):
        x += i * i

    elapsed = time.perf_counter() - start

    result = []
    #result.append(f"Result: {x}")
    result.append(f"Time: {elapsed:.3f} seconds")
    result.append(f"Iterations per second: {N / elapsed:,.0f}")
    return "<br>".join(result)


@bp.route('/media', methods=['GET', 'POST'])
@login_required
@permission_required('manage media')
def admin_media():
    page = request.args.get('page', 1, int)
    user_id = request.args.get('user_id', 0, int)
    files = without_local_only_actors(File.query.join(user_file).filter(user_file.c.file_id == File.id).join(
        User, User.id == user_file.c.user_id), User)   # the onion's accounts' files are managed on the onion (F6)
    if user_id:
        files = files.filter(user_file.c.user_id == user_id)

    files = files.order_by(desc(File.id)).paginate(page=page, per_page=100, error_out=False)
    next_url = url_for('admin.admin_media', page=files.next_num, user_id=user_id) if files.has_next else None
    prev_url = url_for('admin.admin_media', page=files.prev_num, user_id=user_id) if files.has_prev and page != 1 else None

    return render_template('admin/media.html', files=files,
                           next_url=next_url, prev_url=prev_url, user_id=user_id,
                           roles_with=roles_with('manage media'))


@bp.route('/media/<int:file_id>/delete', methods=['POST'])
@login_required
@permission_required('administer all users')
def admin_media_delete(file_id):
    file = db.session.get(File, file_id) or abort(404)
    process_file_delete(file.source_url, file.user.first().id, purge=True)
    flash(_('File deleted.'))
    return redirect(referrer(url_for('admin.admin_media')))


@bp.route('/media/<int:user_id>/delete_all', methods=['POST'])
@login_required
@permission_required('administer all users')
def admin_media_delete_all(user_id):
    if current_app.debug:
        delete_user_files_in_background(user_id)
    else:
        delete_user_files_in_background.delay(user_id)
    flash(_('Files deleted in the background - this might take a while.'))
    return redirect(url_for('admin.admin_media'))


@celery.task
def delete_user_files_in_background(user_id):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):

                files = session.query(File).join(user_file).filter(user_file.c.file_id == File.id)
                files = files.filter(user_file.c.user_id == user_id)
                for file in files:
                    process_file_delete(file.source_url, file.user.first().id, purge=True)

        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


# Vote manipulation detection.
#
VOTE_TARGETING_DAYS = 7
VOTE_NAMESAKE_DAYS = 7


def _vote_span_text(seconds):
    seconds = int(seconds or 0)
    if seconds < 120:
        return ngettext('%(num)d second', '%(num)d seconds', seconds)
    if seconds < 7200:
        return ngettext('%(num)d minute', '%(num)d minutes', seconds // 60)
    if seconds < 172800:
        return ngettext('%(num)d hour', '%(num)d hours', seconds // 3600)
    return ngettext('%(num)d day', '%(num)d days', seconds // 86400)


def _run_vote_query(sql, params):
    """Run one detector under its own time budget.

    Two statements share a 30s gunicorn worker, so each gets 12s: worst case is
    24s plus rendering. SET LOCAL is scoped to the transaction and cannot leak
    into another request via the connection pool. A detector that blows its
    budget degrades to None so the other one still renders - a slow query must
    not turn the whole page into a 500.
    """
    try:
        db.session.execute(text("SET LOCAL statement_timeout = '12s'"))
        return db.session.execute(text(sql), params).all()
    except SQLAlchemyError:
        db.session.rollback()   # the aborted statement poisons the transaction
        return None


def vote_manipulation_findings():
    """The vote findings this storefront's admin is shown: an hour's cache for each set of accounts hidden here, so
    the onion's, which names its own accounts, is never served on the clearnet (follow-up F6)."""
    return _vote_manipulation_findings(accounts_shown_here_sql(sql_file('vote_targeting')),
                                       accounts_shown_here_sql(sql_file('vote_namesake')))


@cache.memoize(timeout=3600)
def _vote_manipulation_findings(targeting_sql, namesake_sql):

    targeting_rows = _run_vote_query(targeting_sql,
                                     {'days': VOTE_TARGETING_DAYS, 'min_votes': 10,
                                      'min_focus': 0.5, 'min_communities': 4,
                                      'min_rate': 6.0})
    namesake_rows = _run_vote_query(namesake_sql,
                                    {'days': VOTE_NAMESAKE_DAYS, 'min_votes': 5})

    targeting = []
    for row in (targeting_rows or []):
        targeting.append({
            'voter': row.voter_label,
            'target': row.target_label,
            'votes': row.votes,
            'against': row.downs > 0,
            'communities': row.communities,
            'share_pct': int(row.share_pct),
            'span': _vote_span_text(row.span_seconds),
            # "too fast to be human" is the more damning of the two reasons, so
            # it wins when a row qualifies on both counts
            'too_fast': row.per_min >= 6.0,
        })

    # One row per (copy -> target); fold them into one entry per target so the
    # admin sees "seven accounts called vegan_joe" rather than seven rows.
    groups = {}
    for row in (namesake_rows or []):
        g = groups.setdefault(row.target_label, {
            'username': row.username, 'target': row.target_label,
            'accounts': [], 'votes': 0, 'ups': 0, 'downs': 0,
        })
        g['accounts'].append({'label': row.voter_label, 'votes': row.votes})
        g['votes'] += row.votes
        g['ups'] += row.ups
        g['downs'] += row.downs
    namesakes = sorted(groups.values(),
                       key=lambda g: (len(g['accounts']), g['votes']), reverse=True)

    return {
        'targeting': targeting,
        'namesakes': namesakes,
        'targeting_failed': targeting_rows is None,
        'namesake_failed': namesake_rows is None,
        'targeting_days': VOTE_TARGETING_DAYS,
        'namesake_days': VOTE_NAMESAKE_DAYS,
        'generated': utcnow(),
    }


@bp.route('/votes', methods=['GET'])
@login_required
@permission_required('view vote analytics')
def admin_votes():
    if request.args.get('refresh'):
        cache.delete_memoized(_vote_manipulation_findings)   # every storefront's
        return redirect(url_for('admin.admin_votes'))
    findings = vote_manipulation_findings()
    if findings['targeting_failed'] or findings['namesake_failed']:
        cache.delete_memoized(vote_manipulation_findings)
    return render_template('admin/votes.html',
                           findings=findings,
                           roles_with=roles_with('view vote analytics'))


@bp.route('/votes_for_noone', methods=['GET'])
@login_required
@permission_required('view vote analytics')
def admin_votes_for_noone():
    rows = db.session.execute(text(accounts_shown_here_sql(sql_file('accounts_no_votes')))).all()
    return render_template('admin/votes_for_noone.html',
                           rows=rows,
                           roles_with=roles_with('view vote analytics'))


@bp.route('/serial_downvoters', methods=['GET'])
@login_required
@permission_required('view vote analytics')
def admin_votes_serial_downvoters():
    rows = db.session.execute(text(accounts_shown_here_sql(sql_file('serial_downvoters')))).all()
    return render_template('admin/votes_serial_downvoters.html',
                           rows=rows,
                           roles_with=roles_with('view vote analytics'))


@bp.route('/votes_without_posting', methods=['GET'])
@login_required
@permission_required('view vote analytics')
def admin_votes_without_posting():
    rows = db.session.execute(text(accounts_shown_here_sql(sql_file('votes_without_posting')))).all()
    return render_template('admin/votes_without_posting.html',
                           rows=rows,
                           roles_with=roles_with('view vote analytics'))


@bp.route('/high_posts_per_day', methods=['GET'])
@login_required
@permission_required('view vote analytics')
def admin_high_posts_per_day():
    rows = db.session.execute(text(accounts_shown_here_sql(sql_file('high_posts_per_day')))).all()
    return render_template('admin/high_posts_per_day.html',
                           rows=rows,
                           roles_with=roles_with('view vote analytics'))


@bp.route('/no_link_diversity', methods=['GET'])
@login_required
@permission_required('view vote analytics')
def admin_no_link_diversity():
    rows = db.session.execute(text(accounts_shown_here_sql(sql_file('no_link_diversity')))).all()
    return render_template('admin/no_link_diversity.html',
                           rows=rows,
                           roles_with=roles_with('view vote analytics'))


@bp.route('/old_silent_voters', methods=['GET'])
@login_required
@permission_required('view vote analytics')
def admin_old_silent_voters():
    # The all-time query takes ~40s+ on a large instance - too slow for a web request - so it
    # runs in the background and the results are emailed.
    if current_app.debug:
        email_old_silent_voters_report(current_user.id)
    else:
        email_old_silent_voters_report.delay(current_user.id)
    flash(_('The report is being generated and will be emailed to %(email)s.', email=current_user.email))
    return redirect(referrer(url_for('admin.admin_votes')))


@bp.route('/old_silent_voters_weekly', methods=['GET'])
@login_required
@permission_required('view vote analytics')
def admin_old_silent_voters_weekly():
    rows = db.session.execute(text(sql_file('old_voters_by_community_in_the_last_week'))).all()
    return render_template('admin/old_silent_voters.html',
                           rows=rows, title=_('Old silent voters - grouped by community - in the last week'),
                           roles_with=roles_with('view vote analytics'))


@bp.route('/users/mass_ban', methods=['GET', 'POST'])
@login_required
@permission_required('administer all users')
def admin_users_mass_ban():
    form = MassBanForm()
    if form.validate_on_submit():
        count = 0
        for ap_id in get_mass_ban_ids(form.users_to_ban.data):
            user_to_ban = find_actor_or_create(ap_id, create_if_not_found=False)
            # an address can name a community or a feed, and ban_user refuses (403) one this admin may not ban:
            # each is passed over, not the end of the whole list
            if not isinstance(user_to_ban, User) or user_to_ban.banned or not may_ban(current_user, user_to_ban):
                continue
            # construct form object that ban_user expects
            ban_form = SimpleNamespace(
                person_id=user_to_ban.id,
                purge=SimpleNamespace(data=form.purge.data),
                ip_address=SimpleNamespace(data=False),
                reason=SimpleNamespace(data=form.reason.data),
                flush=SimpleNamespace(data=False),
            )
            ban_user(ban_form, SRC_WEB, None, quiet=True)
            count += 1

        flash(_('Banned %(count)d users.', count=count))

    return render_template('admin/users_mass_ban.html',
                           form=form,
                           roles_with=roles_with('administer all users'))


@bp.route('/users/auto_ban', methods=['GET', 'POST'])
@login_required
@permission_required('administer all users')
def admin_users_auto_ban():
    form = AutoBanForm()
    if form.validate_on_submit():
        instance_ids = get_auto_ban_instance_ids(form.instances.data.lower())
        set_setting('auto_ban_instances', instance_ids)
        set_setting('auto_ban_instances_keywords', form.keywords.data.lower())

        flash(_('Saved'))

        return redirect(url_for('admin.admin_users'))

    if request.method == 'GET':   # a refused post shows what was typed
        if instance_ids := get_setting('auto_ban_instances', []):
            instances = Instance.query.filter(Instance.id.in_(instance_ids)).all()
            form.instances.data = "\n".join([instance.domain for instance in instances])
        form.keywords.data = get_setting('auto_ban_instances_keywords', '')   # kept even with no instance listed

    return render_template('admin/users_auto_ban.html',
                           form=form,
                           roles_with=roles_with('administer all users'))


# Posts hidden from the whole site (app.shared.site_hidden): listed to who may show them again ----------------------

@bp.route('/hidden_posts')
@login_required
@permission_held_anywhere(site_hidden.PERMISSION)
def admin_hidden_posts():
    """The posts hidden from every read without being deleted, in the communities of the holder's domains, newest
    hidden first, each with who hid it, why, and a button to show it again."""
    page = request.args.get('page', 1, type=int)
    posts = site_hidden.hidden_posts(scope_for(site_hidden.PERMISSION).domains)
    posts = posts.paginate(page=max(page, 1), per_page=50, error_out=False)
    hiders = {user.id: user for user in User.query.filter(User.id.in_({post.site_hidden_by for post in posts.items
                                                                         if post.site_hidden_by}))}
    return render_template('admin/hidden_posts.html', title=_('Hidden posts'), posts=posts, hiders=hiders,
                           next_url=url_for('admin.admin_hidden_posts', page=posts.next_num) if posts.has_next else None,
                           prev_url=url_for('admin.admin_hidden_posts', page=posts.prev_num) if posts.has_prev else None)


@bp.route('/hidden_posts/<int:hidden_post_id>/show', methods=['POST'])
@login_required
def admin_hidden_post_show(hidden_post_id):
    """Show a hidden post again. A post that is not hidden, one the person may not act on and an id nobody holds are
    one 404."""
    post = site_hidden.hidden_post(current_user, hidden_post_id) or abort(404)
    site_hidden.show(post, current_user)
    flash(_('The post is shown again.'))
    return redirect(url_for('admin.admin_hidden_posts'))


# The server's watched words (app.shared.watched_words): lists whose names tag content for review -------------------

def _words_of(text: str) -> list[str]:
    return [line for line in (text or '').splitlines() if line.strip()]


@bp.route('/watched_words', methods=['GET', 'POST'])
@login_required
@permission_required(watched_words.PERMISSION)
def admin_watched_words():
    """The server's watched-word lists: add one (a name, a word or phrase per line), and each list's own form to
    rename it, replace its words or delete it. A list's name is the automatic tag of content using its words."""
    if request.method == 'POST':
        try:
            watched_words.create_list(current_user, request.form.get('list_name', ''),
                                      _words_of(request.form.get('words', '')))
            flash(_('List added.'))
        except watched_words.WordsRefused as why:
            flash(str(why), 'error')
        return redirect(url_for('admin.admin_watched_words'))
    return render_template('admin/watched_words.html', title=_('Watched words'), lists=watched_words.lists().all(),
                           core_tags=watched_words.CORE_TAGS)


@bp.route('/watched_words/<int:words_list_id>', methods=['POST'])
@login_required
@permission_required(watched_words.PERMISSION)
def admin_watched_words_edit(words_list_id):
    row = watched_words.find_list(words_list_id) or abort(404)
    try:
        if request.form.get('delete'):
            watched_words.delete_list(row)
            flash(_('List deleted.'))
        else:
            watched_words.update_list(row, request.form.get('list_name', ''),
                                      _words_of(request.form.get('words', '')))
            flash(_('List saved.'))
    except watched_words.WordsRefused as why:
        flash(str(why), 'error')
    return redirect(url_for('admin.admin_watched_words'))
