"""The rest of Pixelfed's own API (spec 2026-11-30-peertube-pixelfed-completion §4), beside app.mastodon.pixelfed: its
`/api/pixelfed/v1/*` paths, which are its `/api/v1.1/*` operations again and are served by the same views; what its
app and Pixelfed's other clients call that maps onto PieFed (an avatar by POST, a status's card, the home timeline and
an account's posts, the person's authorised apps, their two-factor state, the people who opted into the directory);
and, in Pixelfed's (Mastodon's) error shape, what PieFed has no form of: an empty list where none is true, 404 for an
id of something never kept or a feature switched off (as a Pixelfed with it off answers), 403 or 422 for a write it
cannot do, and the administration app.mastodon.pixelfed_admin does not map refused to everyone, admins too.

Shapes are Pixelfed's server's (v0.15.2): ApiV1Dot1Controller, ApiV2Controller, ApiV2Dot1Controller,
LandingController, StoryApiV1Controller."""
from flask import g, jsonify, request
from sqlalchemy import desc
from werkzeug.exceptions import BadRequest, HTTPException

from app.extensions import db
from app.mastodon import bp, pixelfed, routes, stories, timelines
from app.mastodon.compose import create_status
from app.mastodon.direct import direct_lookup
from app.mastodon.entities import account, timestamp
from app.mastodon.extras import find_tag
from app.mastodon.people import _followers_of
from app.mastodon.statuses import Page
from app.models import OAuthApp, OAuthToken, User, UserTotpSecret
from app.oauth_server import tokens
from app.oauth_scopes import covers
from app.oauth_server.protect import insufficient_scope, require_oauth
from app.reads.users import directory_people
from app.storefront import current_storefront, domain_base_url
from app.user.profile_images import replace_avatar
import app.shared.account as shared_account

ADMINISTERED = 'PieFed is administered on its web pages, not through this API'
MENTION_LIMIT = 10   # Pixelfed's
DIRECTORY_PAGE = 20   # Pixelfed's landing directory's page
TIMELINE_DEFAULTS = {'reblogs_enabled': False, 'photo_reblogs_only': False}   # PieFed's home shows no boosts


def _refused(reason: str, status: int = 422):
    return jsonify({'error': reason}), status


def _not_found():
    return _refused('Record not found', 404)


# Pixelfed's /api/pixelfed/v1 paths and its older paths, served by the views of the same operation
ALIASES = [
    ('/api/pixelfed/v1/report', ['POST'], pixelfed.report),
    ('/api/pixelfed/v1/accounts/avatar', ['DELETE'], pixelfed.delete_avatar),
    ('/api/pixelfed/v1/collections/self', ['GET'], pixelfed.nothing_listed),
    ('/api/pixelfed/v1/compose/settings', ['GET'], pixelfed.compose_settings),
    ('/api/pixelfed/v1/direct/lookup', ['POST'], direct_lookup),
    ('/api/pixelfed/v1/discover/accounts/popular', ['GET'], pixelfed.nothing_listed),
    ('/api/pixelfed/v1/discover/posts/hashtags', ['GET'], pixelfed.trending_hashtags),
    ('/api/pixelfed/v1/discover/posts/trending', ['GET'], pixelfed.trending_posts),
    ('/api/v1/discover/posts', ['GET'], pixelfed.trending_posts),
    # StoryApiV1Controller's carousel answers its selfCarousel's shape: the older apps' (PixelDroid's) read
    ('/api/v1.1/stories/carousel', ['GET'], stories.stories_self_carousel),
    ('/api/pixelfed/v1/stories/carousel', ['GET'], stories.stories_self_carousel),
    ('/api/pixelfed/v1/stories/add', ['POST'], stories.story_add),
    ('/api/pixelfed/v1/stories/publish', ['POST'], stories.story_publish),
    ('/api/pixelfed/v1/stories/seen', ['POST'], stories.story_seen),
    ('/api/pixelfed/v1/stories/self-expire/<int:post_id>', ['POST'], stories.story_self_expire),
    ('/api/pixelfed/v1/stories/comment', ['POST'], stories.story_comment),
    ('/api/pixelfed/v1/stories/viewers', ['GET'], stories.story_viewers),
    # Pixelfed's app changes the avatar with a POST
    ('/api/v1/accounts/update_credentials', ['POST'], routes.update_credentials),
    ('/api/v1.1/status/create', ['POST'], create_status),
    ('/api/v1.1/accounts/timelines/home', ['GET'], timelines.home_timeline),
    ('/api/pixelfed/v1/accounts/timelines/home', ['GET'], timelines.home_timeline),
    ('/api/v1.1/accounts/<int:account_id>/posts', ['GET'], timelines.account_statuses),
    ('/api/pixelfed/v1/accounts/<int:account_id>/posts', ['GET'], timelines.account_statuses),
]
for _path, _methods, _view in ALIASES:
    bp.add_url_rule(_path, endpoint='pixelfed_alias_' + _path.strip('/').replace('/', '_').replace('<int:', '')
                    .replace('>', '').replace('-', '_').replace('.', '_'), view_func=_view, methods=_methods)


@bp.route('/api/service/health-check')
def pixelfed_health_check():
    return 'OK', 200, {'Content-Type': 'text/plain; charset=utf-8'}


@bp.route('/api/v1/avatar/update', methods=['POST'])
@require_oauth('write')
def avatar_update():
    """Pixelfed's own avatar upload (`upload`), through the profile page's."""
    upload = request.files.get('upload')
    if upload is None or not upload.filename:
        return _refused('The upload field is required.')
    try:
        replace_avatar(g.oauth_user, upload)
    except BadRequest:
        return _refused('The upload must be an image.')
    return jsonify({'code': 200, 'msg': 'Avatar successfully updated'})


@bp.route('/api/v1/statuses/<status_id>/card')
@require_oauth('read:statuses', optional=True)
def status_card(status_id):
    """Mastodon's older card of a status: the one the status carries, or {} with none."""
    row = timelines._status_row(status_id)
    if row is None:
        return _not_found()
    return jsonify(Page(g.oauth_user, [row]).statuses([row])[0].get('card') or {})


@bp.route('/api/v1/tags/<name>/related')
@require_oauth('read', optional=True)
def related_tags(name):
    """No hashtag's relations are kept here."""
    return jsonify([]) if find_tag(name) is not None else _not_found()


@bp.route('/api/v2/streaming/config')
@require_oauth('read', optional=True)
def streaming_config():
    """Pixelfed answers [] when it broadcasts nothing: no streaming server is run here (Mastodon spec §8.4)."""
    return jsonify([])


@bp.route('/api/v1.2/stories/mention-autocomplete')
@require_oauth('read')
def mention_autocomplete():
    """The person's followers whose name starts with `q`, ten by name, as Pixelfed offers them to mention."""
    query = request.args.get('q', '')
    if not isinstance(query, str) or not 1 <= len(query) <= 120:
        return _refused('q is 1 to 120 characters')
    start = query.removeprefix('@').replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    people = _followers_of(g.oauth_user).filter(User.user_name.ilike(start + '%')).order_by(User.user_name) \
        .limit(MENTION_LIMIT).all()
    return jsonify([account(person, g.oauth_user.id) for person in people])


# the person's own account

SECURITY_READ, SECURITY_WRITE = 'security:read', 'security:write'


@bp.route('/api/v1.1/accounts/two-factor')
@bp.route('/api/pixelfed/v1/accounts/two-factor')
@require_oauth(SECURITY_READ)
def two_factor():
    first = g.oauth_user.totp_secrets.order_by(UserTotpSecret.created_at, UserTotpSecret.id).first()
    return jsonify({'active': first is not None,
                    'setup_at': timestamp(first.created_at) if first is not None and first.created_at else None})


@bp.route('/api/v1.1/accounts/login-activity')
@bp.route('/api/pixelfed/v1/accounts/login-activity')
@require_oauth('read')
def login_activity():
    """No record of each login is kept here (Mastodon spec §8.5)."""
    return jsonify([])


@bp.route('/api/v1.1/accounts/emails-from-pixelfed')
@bp.route('/api/pixelfed/v1/accounts/emails-from-pixelfed')
@require_oauth(SECURITY_READ)
def emails_sent():
    """No record of the mail sent to a person is kept here."""
    return jsonify([])


def _app_token(token: OAuthToken) -> dict:
    status = 'revoked' if token.revoked_at else 'active'
    return {'id': token.id, 'current_session': token.id == g.oauth_token.id,
            'name': (db.session.get(OAuthApp, token.app_id).name or 'Unknown app')[:100],
            'scopes': token.scope.split(), 'revoked': token.revoked_at is not None, 'status': status,
            'created_at': timestamp(token.created_at), 'expires_at': None}


APP_FILTERS = {'active': OAuthToken.revoked_at.is_(None), 'revoked': OAuthToken.revoked_at.isnot(None)}


@bp.route('/api/v1.1/accounts/apps-and-applications')
@bp.route('/api/pixelfed/v1/accounts/apps-and-applications')
@require_oauth(SECURITY_READ)
def authorised_apps():
    """The person's tokens on this domain, newest first, `limit` (1 to 40) a page and `cursor` the position after which
    the next one starts, as a Link."""
    kind = request.args.get('filter', 'all')
    raw_limit, raw_cursor = request.args.get('limit', '10'), request.args.get('cursor', '')
    if kind not in (*APP_FILTERS, 'all') or not raw_limit.isdigit() or not 1 <= int(raw_limit) <= 40 or \
            (raw_cursor and (not raw_cursor.isdigit() or len(raw_cursor) > 10)):
        return _refused('filter, limit or cursor is not one this server takes')
    limit = int(raw_limit)
    query = OAuthToken.query.filter(OAuthToken.user_id == g.oauth_user.id,
                                    OAuthToken.domain == current_storefront().domain)
    if kind in APP_FILTERS:
        query = query.filter(APP_FILTERS[kind])
    if raw_cursor:
        query = query.filter(OAuthToken.id < int(raw_cursor))
    rows = query.order_by(desc(OAuthToken.id)).limit(limit + 1).all()
    response = jsonify([_app_token(token) for token in rows[:limit]])
    if len(rows) > limit:
        response.headers['Link'] = f'<{request.base_url}?filter={kind}&limit={limit}&cursor={rows[limit - 1].id}>; ' \
                                   'rel="next"'
    return response


@bp.route('/api/v1.1/accounts/apps-and-applications/<int:token_id>/revoke', methods=['POST'])
@require_oauth(SECURITY_WRITE)
def revoke_authorised_app(token_id):
    """One of the person's own tokens revoked, as the web's settings page revokes an app; not the one asking."""
    token = OAuthToken.query.filter(OAuthToken.id == token_id, OAuthToken.user_id == g.oauth_user.id,
                                    OAuthToken.domain == current_storefront().domain).first()
    if token is None:
        return _not_found()
    if token.id == g.oauth_token.id:
        return _refused('You cannot revoke the current session. Sign out instead.')
    if token.revoked_at is None:
        tokens.revoke(token)
    return jsonify({'id': token.id, 'revoked': True})


# R1: a person's password and the account itself, from Pixelfed's app or any other, by a request that re-authenticates
# (app.shared.account.reauthenticate): the current password, and on an account with two-factor login a code from its
# secret, which Pixelfed's forms do not send (`code`, the name of Pixelfed's own two-factor step; without it such an
# account is refused, and changes these on the web). Refusals are Laravel's validation answer, as Pixelfed's are.
PIXELFED_REAUTH = {'incorrect_login': ('current_password', 'The password you entered is incorrect'),
                   'missing_totp_token': ('code', 'A two-factor code is required'),
                   'incorrect_totp_token': ('code', 'The two-factor code is incorrect'),
                   'passwords_do_not_match': ('confirm_password', 'The confirm password and new password must match.'),
                   'invalid_password': ('new_password', 'The new password must be 8 to 129 characters.'),
                   'couldnt_update_user': ('current_password', 'This account cannot be deleted')}


def _invalid(refused: Exception):
    if isinstance(refused, HTTPException):   # the limiter's 429 stays a 429, not a wrong password
        raise refused
    reason = str(refused)
    field, message = PIXELFED_REAUTH.get(reason, ('current_password', reason))
    return jsonify({'message': message, 'errors': {field: [message]}}), 422


def _pixelfed_fields() -> dict:
    fields = request.get_json(silent=True)
    return fields if isinstance(fields, dict) else request.form.to_dict()


@bp.route('/api/v1.1/accounts/change-password', methods=['POST'])
@bp.route('/api/pixelfed/v1/accounts/change-password', methods=['POST'])
@require_oauth(SECURITY_WRITE)
def change_password():
    """ApiV1Dot1Controller::accountChangePassword: `current_password`, `new_password`, `confirm_password`. Every token
    of the account ends, this one too (O15): `revoke_other_sessions` asks less, and is read as always true."""
    fields = _pixelfed_fields()
    user = g.oauth_user
    if not isinstance(fields.get('confirm_password'), str):
        return _invalid(Exception('passwords_do_not_match'))
    try:
        shared_account.change_password(user, fields.get('current_password'), fields.get('new_password'),
                                       fields.get('confirm_password'), code=fields.get('code'))
    except Exception as refused:
        return _invalid(refused)
    return jsonify(account(user, user.id, with_source=True))


@bp.route('/api/v2.1/account/remove/permanent', methods=['POST'])
@require_oauth(SECURITY_WRITE)
def remove_account():
    """ApiV2Dot1Controller::accountPermanentDelete: `current_password` (and `code`, see above), with `write` and
    `security:write`, as Pixelfed asks both; deleted as the web's settings page deletes it, never the first account."""
    if not covers(g.oauth_token.scope, 'write'):
        return insufficient_scope('write')
    fields = _pixelfed_fields()
    try:
        shared_account.delete_account(g.oauth_user, fields.get('current_password'), fields.get('code'))
    except Exception as refused:
        return _invalid(refused)
    return jsonify({'message': 'Account deleted'})


@bp.route('/api/v2.1/account/timeline/settings')
@require_oauth('read')
def timeline_settings():
    return jsonify(TIMELINE_DEFAULTS)


@bp.route('/api/v2.1/account/timeline/settings', methods=['POST'])
@require_oauth('write')
def update_timeline_settings():
    """Only what the home timeline already does is taken: it shows no boosts."""
    fields = request.get_json(silent=True)
    fields = fields if isinstance(fields, dict) else request.form.to_dict()
    asked = {name: str(fields[name]).lower() in ('true', '1') for name in TIMELINE_DEFAULTS if name in fields}
    if any(value != TIMELINE_DEFAULTS[name] for name, value in asked.items()):
        return _refused('The home timeline here shows no boosts; this cannot be changed')
    return jsonify(TIMELINE_DEFAULTS)


# the directory

def _directory_entry(person: User) -> dict:
    entity = account(person, None)
    return {'id': person.id, 'name': person.title or person.user_name, 'username': person.user_name,
            'url': entity['url'], 'avatar': entity['avatar'], 'following_count': entity['following_count'],
            'followers_count': entity['followers_count'], 'statuses_count': entity['statuses_count'],
            'bio': person.about or ''}


@bp.route('/api/landing/v1/directory')
@require_oauth('read', optional=True)
def landing_directory():
    """This domain's own people who chose to be found, as the web's people page lists them, twenty a page by
    `cursor`, the position after which the next page starts (Laravel's cursor page, which discovery reads)."""
    raw = request.args.get('cursor', '')
    if raw and (not raw.isdigit() or len(raw) > 10):
        return _refused('cursor is not a position', 400)
    people = directory_people(None, current_storefront().instance_id)
    if raw:
        people = people.filter(User.id < int(raw))
    rows = people.order_by(desc(User.id)).limit(DIRECTORY_PAGE + 1).all()
    shown, more = rows[:DIRECTORY_PAGE], len(rows) > DIRECTORY_PAGE
    path = domain_base_url(current_storefront()) + '/api/landing/v1/directory'
    following = str(shown[-1].id) if more else None
    return jsonify({'data': [_directory_entry(person) for person in shown],
                    'links': {'first': None, 'last': None, 'prev': None,
                              'next': f'{path}?cursor={following}' if following else None},
                    'meta': {'path': path, 'per_page': DIRECTORY_PAGE, 'next_cursor': following,
                             'prev_cursor': None}})


# what PieFed keeps none of

@bp.route('/api/v1.1/directory/listing')
@bp.route('/api/pixelfed/v1/directory/listing')
def server_directory_listing():
    """Pixelfed's listing for pixelfed.org's server directory, given to a holder of its submission key: none is set up
    here, which Pixelfed answers 404."""
    return _not_found()


@bp.route('/api/v1.1/compose/search/location')
@bp.route('/api/pixelfed/v1/compose/search/location')
@bp.route('/api/v1.1/collections/accounts/<int:account_id>')
@bp.route('/api/pixelfed/v1/collections/accounts/<int:account_id>')
@require_oauth('read')
def none_kept(account_id=None):
    """No places or collections are kept here (spec §14.10): an empty list."""
    return jsonify([])


@bp.route('/api/v1.1/collections/add', methods=['POST'])
@bp.route('/api/pixelfed/v1/collections/add', methods=['POST'])
@require_oauth('write')
def nothing_to_keep():
    return _refused('Collections are not kept here')


@bp.route('/api/v1.1/collections/<any(items, view):_kind>/<int:collection_id>')
@bp.route('/api/pixelfed/v1/collections/<any(items, view):_kind>/<int:collection_id>')
@bp.route('/api/v1.1/places/posts/<int:place_id>/<slug>')
@bp.route('/api/pixelfed/v1/places/posts/<int:place_id>/<slug>')
@require_oauth('read')
def never_kept(**kwargs):
    return _not_found()


@bp.route('/api/v1.1/collections/update/<int:collection_id>', methods=['POST'])
@bp.route('/api/pixelfed/v1/collections/update/<int:collection_id>', methods=['POST'])
@bp.route('/api/v1.1/collections/delete/<int:collection_id>', methods=['DELETE'])
@bp.route('/api/pixelfed/v1/collections/delete/<int:collection_id>', methods=['DELETE'])
@bp.route('/api/v1.1/collections/remove', methods=['POST'])
@bp.route('/api/pixelfed/v1/collections/remove', methods=['POST'])
@require_oauth('write')
def never_kept_write(**kwargs):
    return _not_found()


@bp.route('/api/v1.1/auth/<any(iar, iarc):_kind>', methods=['POST'])
@bp.route('/api/v1.1/auth/iarer')
def in_app_registration(_kind=None):
    """Pixelfed's older in-app sign-up (a link mailed, iar/iarc/iarer), which a Pixelfed with it off answers 404 (and
    whose pre-flight, iarpfc, says is off). Its code sign-up, and admin invites as referral codes, are served
    (app.mastodon.pixelfed_signup)."""
    return _refused('Signing up in the app is not offered here: sign up on the web', 404)


@bp.route('/api/v0/groups')
@bp.route('/api/v0/groups/<path:_rest>', methods=['GET', 'POST'])
def groups(_rest=''):
    """Pixelfed's groups, which a Pixelfed with them off answers 404: PieFed's communities are its own API's."""
    return _not_found()


@bp.route('/api/admin/<path:_rest>')
@require_oauth('read')
def administration(**kwargs):
    """What of Pixelfed's administration is not mapped (spec §11.4, §14.5): none of the app's own screens; any other
    path Pixelfed's admin API does not have."""
    return _refused(ADMINISTERED, 403)


@bp.route('/api/admin/<path:_rest>', methods=['POST'])
@require_oauth('write')
def administration_write(**kwargs):
    return _refused(ADMINISTERED, 403)
