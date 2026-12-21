"""A person's own account from a Mastodon app beyond update_credentials (app.mastodon.routes): signing up, the emailed
check sent again, the profile (Mastodon 4.5's editing of it, avatar and banner removal), private notes on others, and
OpenID Connect's userinfo. Each runs through what the web's pages run, with their checks.

Signing up is the web form's rules over the alpha API's registration (app.auth.util.register_user_from_api): its
gates, captcha and terms, its rate, and its openness on a private instance. A token is issued only for an account that
may act at once; one whose address must be checked or whose application waits for an admin is made, and answered 403
with Mastodon's reason and no token (the app signs in once it may, as on the web). Every token checks the same again
when used (app.oauth_server.tokens.usable_user).

What PieFed has no form of answers as Mastodon answers a refusal: featuring accounts on a profile (endorsements,
pins), which PieFed's profiles do not show, and removing a follower, which PieFed offers nowhere but by blocking them."""
import time

from flask import g, jsonify, request

import app.api.alpha.views as alpha_views
from app.extensions import cache, db, limiter
from app.api.alpha.routes import is_trusted_request
from app.auth.util import register_user_from_api, resend_verification
from app.bearer import bearer_credentials
from app.mastodon import bp
from app.mastodon.entities import absolute
from app.mastodon.errors import failure
from app.mastodon.relations import _person, relationship
from app.mastodon.routes import apply_profile, profile_fields
from app.models import User
from app.oauth_scopes import covers
from app.oauth_server import tokens
from app.oauth_server.protect import insufficient_scope, record_use, require_oauth
from app.profile_privacy import FOLLOWERS_LIST, followers_of
from app.storefront import current_storefront, domain_base_url
from app.shared import featured
from app.user.profile_images import remove_avatar_of, remove_cover_of
from app.user.utils import insert_or_update_user_note
from app.utils import user_notes

REGISTER_LIMIT = '300 per day;10 per 5 minutes'   # the web form's (app.auth.routes.register), a bucket of its own
CONFIRMATION_LIMIT = '300 per day;10 per 5 minutes'   # the web's resend page (app.auth.routes.resend_email)
MAX_NOTE = 2000


def _not_found():
    return jsonify({'error': 'Record not found'}), 404


def _fields() -> dict:
    body = request.get_json(silent=True) if request.is_json else request.form
    return body if isinstance(body, dict) else {}


def _truthy(value) -> bool:
    return value is True or str(value).lower() in ('1', 'true', 'on')


@bp.route('/api/v1/accounts', methods=['POST'])
@require_oauth('write:accounts', user_required=False, public=True)
def register():
    """Mastodon's sign-up, with the app's own token (as on the web, someone signed in does not sign up again)."""
    if g.oauth_user is not None:
        return jsonify({'error': 'This method requires an app token'}), 403
    fields = _fields()
    if not _truthy(fields.get('agreement')):
        return jsonify({'error': 'Validation failed: Agreement must be accepted'}), 422
    text = {name: fields.get(name) if isinstance(fields.get(name), str) else '' for name in
            ('username', 'email', 'password', 'reason')}
    data = {'username': text['username'], 'email': text['email'], 'password': text['password'],
            'password_verify': text['password'], 'answer': text['reason']}
    with limiter.limit(REGISTER_LIMIT, scope='mastodon-register', exempt_when=is_trusted_request):
        try:
            user, _answer, usable = register_user_from_api(data)
        except Exception as error:   # the web form's refusals, each a bare Exception carrying its reason
            return failure(error)
    if not usable:
        # made, but not yet able to sign in: no token, and Mastodon's own words for why its login would be refused
        if not user.verified:
            reason = 'Your login is missing a confirmed e-mail address'
        elif user.banned:
            reason = 'Your login is currently disabled'
        else:
            reason = 'Your login is currently pending approval'
        return jsonify({'error': reason}), 403
    scope = g.oauth_token.scope
    access, _none = tokens.issue_token(g.oauth_token.app, user, scope, with_refresh=False)
    return jsonify({'access_token': access, 'token_type': 'Bearer', 'scope': scope, 'created_at': int(time.time())})


def _pending_token():
    """The token of this request when it names a person whose address is unchecked, or the refusal: Mastodon lets an
    unconfirmed account's token ask for its check again, and nothing else, which is what this allows."""
    credentials = bearer_credentials(request.headers.get('Authorization'))
    token = tokens.token_for(credentials) if credentials is not None else None
    user = db.session.get(User, token.user_id) if token is not None and token.user_id else None
    if user is None or user.ap_id is not None or user.banned or user.deleted:
        response = jsonify({'error': 'The access token is invalid'})
        response.headers['WWW-Authenticate'] = 'Bearer error="invalid_token"'
        return None, (response, 401)
    if not covers(token.scope, 'write:accounts'):
        return None, insufficient_scope('write:accounts')
    if user.verified or user.registration_pending_since is not None:
        return None, (jsonify({'error': 'This method is only available while the e-mail is awaiting confirmation'}),
                      403)
    record_use(token)
    return user, None


@bp.route('/api/v1/emails/confirmations', methods=['POST'])
def resend_confirmation():
    """The emailed check sent again, as the web's resend page sends it. A new address is not taken: changing an
    unchecked account's address is offered nowhere on the web."""
    user, refusal = _pending_token()
    if refusal is not None:
        return refusal
    email = _fields().get('email')
    if email and (not isinstance(email, str) or email.strip().lower() != (user.email or '').lower()):
        return jsonify({'error': 'Validation failed: the address cannot be changed here'}), 422
    with limiter.limit(CONFIRMATION_LIMIT, scope='mastodon-confirmation', exempt_when=is_trusted_request):
        try:
            resend_verification(user)
        except Exception:
            return jsonify({'error': 'The email could not be sent'}), 503
    return jsonify({})



def _profile(user: User) -> dict:
    avatar, header = absolute(user.avatar_image()), absolute(user.cover_image())
    return {'id': str(user.id), 'display_name': user.title or '', 'note': user.about or '',
            'fields': [{'name': field.label, 'value': field.text} for field in user.extra_fields],
            'avatar': avatar, 'avatar_static': avatar, 'avatar_description': '', 'header': header,
            'header_static': header, 'header_description': '', 'locked': bool(user.ap_manually_approves_followers),
            'bot': bool(user.bot), 'hide_collections': followers_of(user) != FOLLOWERS_LIST,
            'discoverable': bool(user.searchable), 'indexable': bool(user.indexable), 'show_media': True,
            'show_media_replies': True, 'show_featured': True, 'attribution_domains': []}


@bp.route('/api/v1/profile')
@require_oauth('read:accounts')
def profile():
    return jsonify(_profile(g.oauth_user))


# What a profile of Mastodon's has and PieFed's does not, with the one value PieFed's always has
_FIXED = {'avatar_description': '', 'header_description': '', 'show_media': True, 'show_media_replies': True,
          'show_featured': True}


@bp.route('/api/v1/profile', methods=['PATCH'])
@require_oauth('write:accounts')
def update_profile():
    """update_credentials' fields (app.mastodon.routes.apply_profile). Asking for what PieFed's profile cannot be
    (image descriptions, hidden media tabs, attribution domains) is refused before anything changes."""
    fields = profile_fields()
    if fields is not None:
        for name, value in _FIXED.items():
            given = fields.get(name)
            if given is not None and (str(given).strip() if isinstance(value, str) else _truthy(given)) != value:
                return jsonify({'error': f'Validation failed: {name} cannot be set here'}), 422
        domains = fields.get('attribution_domains') or fields.get('attribution_domains[]')
        if domains:
            return jsonify({'error': 'Validation failed: attribution_domains cannot be set here'}), 422
    refusal = apply_profile(g.oauth_user, fields)
    return refusal if refusal is not None else jsonify(_profile(g.oauth_user))


@bp.route('/api/v1/profile/avatar', methods=['DELETE'])
@require_oauth('write:accounts')
def delete_profile_avatar():
    remove_avatar_of(g.oauth_user)
    return jsonify(_profile(g.oauth_user))


@bp.route('/api/v1/profile/header', methods=['DELETE'])
@require_oauth('write:accounts')
def delete_profile_header():
    remove_cover_of(g.oauth_user)
    return jsonify(_profile(g.oauth_user))


@bp.route('/api/v1/accounts/<int:account_id>/note', methods=['POST'])
@require_oauth('write:accounts')
def set_note(account_id):
    """The viewer's private note on an account, as the web's note on a profile; an empty one clears it."""
    person = _person(account_id)
    if person is None:
        return _not_found()
    comment = _fields().get('comment') or ''
    if not isinstance(comment, str) or len(comment) > MAX_NOTE:
        return jsonify({'error': f'Validation failed: the note is not text of at most {MAX_NOTE} characters'}), 422
    insert_or_update_user_note(comment.strip(), person, owner=g.oauth_user)
    cache.delete_memoized(alpha_views.user_view)
    cache.delete_memoized(user_notes, g.oauth_user.id)
    return jsonify(relationship(g.oauth_user, person.id))


ENDORSE_REFUSALS = {'not_following': 'You must be following this account to endorse it',
                    'cannot_endorse_self': 'You cannot endorse yourself',
                    'too_many': 'You endorse as many accounts as can be'}


@bp.route('/api/v1/accounts/<int:account_id>/endorse', methods=['POST'])
@bp.route('/api/v1/accounts/<int:account_id>/pin', methods=['POST'])
@require_oauth('write:accounts')
def endorse(account_id):
    """R7: the account featured on the person's profile, while they follow it (app.shared.featured); the
    Relationship."""
    person = _person(account_id)
    if person is None:
        return _not_found()
    try:
        featured.endorse(g.oauth_user, person)
    except Exception as refused:
        return jsonify({'error': f'Validation failed: {ENDORSE_REFUSALS.get(str(refused), str(refused))}'}), 422
    return jsonify(relationship(g.oauth_user, person.id))


@bp.route('/api/v1/accounts/<int:account_id>/unendorse', methods=['POST'])
@bp.route('/api/v1/accounts/<int:account_id>/unpin', methods=['POST'])
@require_oauth('write:accounts')
def unendorse(account_id):
    person = _person(account_id)
    if person is None:
        return _not_found()
    featured.unendorse(g.oauth_user.id, person.id)
    return jsonify(relationship(g.oauth_user, person.id))


@bp.route('/api/v1/accounts/<int:account_id>/lists')
@require_oauth('read:lists')
def account_lists(account_id):
    """A list here is a community the viewer joined (ruling M2), which holds no accounts: no list holds this one."""
    return jsonify([]) if _person(account_id) is not None else _not_found()


@bp.route('/oauth/userinfo', methods=['GET', 'POST'])
@require_oauth('profile')
def userinfo():
    """OpenID Connect's claims about the token's person (Mastodon 4.4)."""
    user = g.oauth_user
    return jsonify({'iss': domain_base_url(current_storefront()) + '/', 'sub': user.profile_id(),
                    'name': user.display_name(), 'preferred_username': user.user_name, 'profile': user.public_url(),
                    'picture': absolute(user.avatar_image())})
