"""Pixelfed's archive and its app and web settings, mapped onto what PieFed has (spec
2026-11-30-peertube-pixelfed-completion §14.10, §14.13).

- **The archive** (ApiV1Dot1Controller::archive, unarchive, archivedPosts) hides one's own post and keeps it to bring
  back. PieFed's own delete does the same: an author's deleted post stays, restorable by its author
  (`app.shared.post.delete_post`, `restore_post`, the web's Delete and Restore), and is federated as a Delete and its
  undoing, so other servers stop showing it too. Archiving is that delete, the archive the person's posts they deleted
  themselves, unarchiving that restore. A comment is not archived (Pixelfed archives top-level posts alone); a post its
  moderators removed is neither listed nor restored (D421), and a post hidden from the whole site is none (§14.1).
- **The app's settings** (UserAppSettingsController): Pixelfed's defaults, but `media.always_show_cw`, which is the NSFW
  filter's Show (`user.hide_nsfw` 0); turned off, a shown filter becomes Blur, the filter's own "behind a warning". The
  rest are the app's own screens, which PieFed keeps none of: each stays at Pixelfed's default, a change taken and
  ignored (§14.13), since the app sends every setting on each save and the NSFW filter's change must still hold.
- **The web's settings** (getWebSettings, setWebSettings): `enable_reblogs` is false, as the home timeline shows no
  boosts; a change to it or to `hide_reblog_banner` is taken and ignored (§14.13)."""
from flask import g, jsonify, request
from sqlalchemy import desc

from app.extensions import db
from app.constants import SRC_API
from app.mastodon import bp, ids
from app.mastodon.readable import archived_readable, readable
from app.mastodon.statuses import Page
from app.models import Post
from app.oauth_server.protect import require_oauth
from app.shared import post as shared_post
from app.storefront import current_storefront, domain_base_url
from app.utils import Authorised, user_in_restricted_country

ARCHIVE_PAGE = 10   # Pixelfed's cursorPaginate(10)
ARCHIVE_SCAN = 200   # rows looked through for a page, past any a reader may no longer see
NSFW_SHOW, NSFW_BLUR = 0, 2   # user.hide_nsfw: 0 show, 1 hide, 2 blur, 3 semi-transparent

# AccountAppSettingsService::default(), v0.15.2
APP_DEFAULTS = {'timelines': {'show_public': False, 'show_network': False, 'hide_likes_shares': False},
                'media': {'hide_public_behind_cw': True, 'always_show_cw': False, 'show_alt_text': False},
                'appearance': {'links_use_in_app_browser': True, 'theme': 'system'}}
THEMES = ('light', 'dark', 'system')
KEPT = ('media', 'always_show_cw')
WEB_FIELDS = ('enable_reblogs', 'hide_reblog_banner')
TRUE_WORDS, FALSE_WORDS = ('1', 'true', 'on', 'yes'), ('0', 'false', 'off', 'no', '')


def _laravel(field: str, message: str):
    """Laravel's validation answer, as Pixelfed's."""
    return jsonify({'message': message, 'errors': {field: [message]}}), 422


def _boolean(value):
    """Laravel's boolean, as StoreUserAppSettings::toBoolean reads it (FILTER_VALIDATE_BOOLEAN), or None."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        word = value.strip().lower()
        if word in TRUE_WORDS:
            return True
        if word in FALSE_WORDS:
            return False
    return None


def _fields() -> dict:
    fields = request.get_json(silent=True)
    return fields if isinstance(fields, dict) else request.form.to_dict()


# the archive

def _own_post(raw: str, archived: bool):
    """The person's own post `raw` names, as archived (deleted by them) or not, or None."""
    row = ids.find_status(raw)
    if not isinstance(row, Post) or row.user_id != g.oauth_user.id:
        return None
    return row if (archived_readable(row, g.oauth_user.id) if archived else readable(row, g.oauth_user.id)) else None


def _archive_refused(error: Exception):
    db.session.rollback()
    return jsonify({'error': str(error) or 'This action is not allowed'}), 422


@bp.route('/api/v1.1/archive/add/<status_id>', methods=['POST'])
@bp.route('/api/pixelfed/v1/archive/add/<status_id>', methods=['POST'])
@require_oauth('write')
def archive_post(status_id):
    """ApiV1Dot1Controller::archive: the author's own delete; one already archived is answered as done."""
    if _own_post(status_id, archived=True) is not None:
        return jsonify([200])
    post = _own_post(status_id, archived=False)
    if post is None:
        return jsonify({'error': 'Record not found'}), 404
    try:
        shared_post.delete_post(post.id, True, SRC_API, Authorised(g.oauth_user))
    except Exception as error:
        return _archive_refused(error)
    return jsonify([200])


@bp.route('/api/v1.1/archive/remove/<status_id>', methods=['POST'])
@bp.route('/api/pixelfed/v1/archive/remove/<status_id>', methods=['POST'])
@require_oauth('write')
def unarchive_post(status_id):
    """ApiV1Dot1Controller::unarchive: the author's restore; one not archived is answered as done."""
    if _own_post(status_id, archived=False) is not None:
        return jsonify([200])
    post = _own_post(status_id, archived=True)
    if post is None:
        return jsonify({'error': 'Record not found'}), 404
    try:
        shared_post.restore_post(post.id, SRC_API, Authorised(g.oauth_user))
    except Exception as error:
        return _archive_refused(error)
    return jsonify([200])


@bp.route('/api/v1.1/archive/list')
@bp.route('/api/pixelfed/v1/archive/list')
@require_oauth('read')
def archived_posts():
    """ApiV1Dot1Controller::archivedPosts: the person's archived posts, newest first, ten a page by `cursor` (the
    position after which the next page starts), in Laravel's cursor page."""
    raw = request.args.get('cursor', '')
    if raw and (not raw.isdigit() or len(raw) > 10):
        return jsonify({'error': 'cursor is not a position'}), 400
    me = g.oauth_user
    query = Post.query.filter(Post.user_id == me.id, Post.deleted.is_(True), Post.deleted_by == me.id)
    if raw:
        query = query.filter(Post.id < int(raw))
    shown, last = [], None
    for post in query.order_by(desc(Post.id)).limit(ARCHIVE_SCAN).all():
        if len(shown) == ARCHIVE_PAGE:
            break
        last = post
        if archived_readable(post, me.id):
            shown.append(post)
    more = last is not None and query.filter(Post.id < last.id).first() is not None
    path = domain_base_url(current_storefront()) + request.path
    following = str(last.id) if more else None
    return jsonify({'data': Page(me, shown).statuses(shown) if shown else [],
                    'links': {'first': None, 'last': None, 'prev': None,
                              'next': f'{path}?cursor={following}' if following else None},
                    'meta': {'path': path, 'per_page': ARCHIVE_PAGE, 'next_cursor': following, 'prev_cursor': None}})


# the app's settings

def _app_settings(user) -> dict:
    common = {section: dict(values) for section, values in APP_DEFAULTS.items()}
    common['media']['always_show_cw'] = user.hide_nsfw == NSFW_SHOW
    return {'id': str(user.id), 'username': user.user_name, 'updated_at': None, 'common': common}


@bp.route('/api/pixelfed/v1/app/settings')
@require_oauth('read')
def app_settings():
    return jsonify(_app_settings(g.oauth_user))


def _asked_settings(common) -> tuple[dict | None, tuple | None]:
    """StoreUserAppSettings' rules over `common`: each setting required, a boolean but the theme; the settings asked,
    or the field refused and why."""
    if not isinstance(common, dict):
        return None, ('common', 'The common field is required and must be an array.')
    asked = {}
    for section, values in APP_DEFAULTS.items():
        given = common.get(section)
        given = given if isinstance(given, dict) else {}
        for name, default in values.items():
            field = f'common.{section}.{name}'
            if name == 'theme':
                value = given.get(name)
                if value not in THEMES:
                    return None, (field, f'The selected {field} is invalid.')
            else:
                value = _boolean(given.get(name))
                if value is None:
                    return None, (field, f'The {field} field must be true or false.')
            asked[(section, name)] = value
    return asked, None


@bp.route('/api/pixelfed/v1/app/settings', methods=['POST'])
@require_oauth('write')
def store_app_settings():
    """UserAppSettingsController::store: the NSFW filter's Show taken, through the rule the settings page keeps (hidden
    where the law hides it). Every other setting is the app's own screen, which PieFed keeps none of: a valid change
    to one is taken and ignored, not stored, and the answer shows it at Pixelfed's default, so the app sees it did not
    hold. The app sends every setting on each save, so refusing one would also refuse the NSFW filter beside it."""
    asked, refusal = _asked_settings(_fields().get('common'))
    if refusal:
        return _laravel(*refusal)
    user = g.oauth_user
    if asked[KEPT] and user.hide_nsfw != NSFW_SHOW:
        if user_in_restricted_country(user):
            return _laravel('common.media.always_show_cw',
                            'NSFW content is hidden due to legal restrictions in your country.')
        user.hide_nsfw = NSFW_SHOW
    elif not asked[KEPT] and user.hide_nsfw == NSFW_SHOW:
        user.hide_nsfw = NSFW_BLUR
    db.session.commit()
    return jsonify(_app_settings(user))


# the web's settings

@bp.route('/api/pixelfed/v1/web/settings')
@require_oauth('read')
def web_settings():
    return jsonify({'enable_reblogs': False})


@bp.route('/api/pixelfed/v1/web/settings', methods=['POST'])
@require_oauth('write')
def store_web_settings():
    """ApiV1Dot1Controller::setWebSettings: `field` and `value`, a boolean. Neither is a setting PieFed keeps (its home
    timeline shows no boosts, and so no boost banner), so a change is taken and ignored, not stored: `GET` still
    answers `enable_reblogs` false."""
    fields = _fields()
    field, value = fields.get('field'), fields.get('value')
    if field not in WEB_FIELDS:
        return _laravel('field', 'The selected field is invalid.')
    if value is None:
        return _laravel('value', 'The value field is required.')
    if _boolean(value) is None:
        return _laravel('value', 'The value field must be true or false.')
    return jsonify([200])
