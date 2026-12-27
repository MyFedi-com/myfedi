"""The OAuth 2 endpoints client apps call (spec docs/superpowers/specs/2026-11-07-mastodon-client-api-design.md §3.1)."""
from urllib.parse import parse_qs, urlsplit

from authlib.common.urls import add_params_to_uri
from authlib.oauth2 import OAuth2Error
from flask import abort, jsonify, make_response, redirect, request, url_for
from flask_babel import lazy_gettext as _l
from flask_login import current_user

from app.extensions import limiter
from app.models import OAuthApp
from app.oauth_scopes import GPODDER_SCOPE, SCOPES, is_admin, parse_scope
from app.oauth_server import admin_scopes, bp, tokens
from app.oauth_server.cimd import TemporarilyUnavailable
from app.oauth_server.registration import OOB, Invalid as _Invalid, redirect_uris as _redirect_uris, \
    website as _website
from app.oauth_server.server import server
from app.storefront import current_storefront, domain_base_url, storefront_url
from app.utils import login_required, render_template

def _refuse(reason: str):
    return jsonify({'error': f'Validation failed: {reason}'}), 422


@bp.route('/api/v1/apps', methods=['POST'])
@limiter.limit('30 per 5 minutes;300 per day', methods=['POST'])
def register_app():
    """Mastodon's app registration: open to anyone, as Mastodon's is; the secret is shown here once."""
    fields = request.get_json(silent=True) if request.is_json else request.form
    if not isinstance(fields, dict) and fields is not request.form:
        return _refuse("Name can't be blank")
    name = fields.get('client_name')
    name = name.strip() if isinstance(name, str) else ''
    website = fields.get('website') or None
    try:
        if not name:
            raise _Invalid("Name can't be blank")
        if len(name) > 255:
            raise _Invalid('Name is too long')
        website = _website(website)
        redirect_uris = _redirect_uris(fields.get('redirect_uris'))
        try:
            scope = parse_scope(fields.get('scopes'))
        except ValueError as unknown:   # named, so an app's developer knows which
            raise _Invalid(f'Scopes are invalid ({unknown})') from None
    except _Invalid as invalid:
        return _refuse(str(invalid))
    registered, client_secret = tokens.register_app(name, redirect_uris, scope, website)
    return jsonify({'id': str(registered.id), 'name': registered.name, 'website': registered.website,
                    'scopes': scope.split(), 'redirect_uri': '\n'.join(redirect_uris), 'redirect_uris': redirect_uris,
                    'client_id': registered.client_id, 'client_secret': client_secret, 'client_secret_expires_at': 0})


SCOPE_LABELS = {
    'read': _l('Read everything your account can see, including your private messages'),
    'write': _l('Post, vote, send private messages, and change your account and its settings'),
    'follow': _l('Follow, block and mute people and communities'),
    'push': _l('Receive notifications'),
    'profile': _l('See your profile'),
    # the granular scopes an ActivityPub client-to-server app asks for (C2S spec 2026-12-18)
    'read:statuses': _l('Read the posts and comments your account can see, and your private messages'),
    'write:statuses': _l('Write, edit and delete your posts, comments and private messages, and boost posts'),
    'read:favourites': _l('See the posts and comments you have upvoted'),
    'read:notifications': _l('See your notifications'),
    'write:favourites': _l('Upvote and downvote posts and comments, and undo your votes'),
    'read:follows': _l('See the people, communities and hashtags you follow, your follow requests, and your blocks, '
                       'mutes and private notes on people'),
    'write:follows': _l('Follow and unfollow people and communities'),
    'read:blocks': _l('See the people, communities, servers and websites you have blocked'),
    'write:blocks': _l('Block and unblock people, communities, servers and websites'),
    # mutes and keyword filters (C2S stage 27, spec 2026-12-26-c2s-mutes-filters-design §4.5a)
    'read:mutes': _l('See the people you have muted'),
    'write:mutes': _l('Mute and unmute people'),
    'read:filters': _l('See your keyword filters'),
    'write:filters': _l('Make, change and delete your keyword filters'),
    'write:reports': _l('Report posts, comments, conversations, people and communities'),
    'write:accounts': _l('Change your profile and your account\'s settings'),
    'write:media': _l('Upload pictures and other media for your posts and your profile'),
    # saves (C2S stage 22, spec 2026-12-24-c2s-votes-boosts-saves-design S3)
    'read:bookmarks': _l('See the posts and comments you have saved'),
    'write:bookmarks': _l('Save posts and comments, and unsave them'),
    'admin:read': _l('Read moderation and admin data, as far as your role allows'),
    'admin:write': _l('Moderate and administer, as far as your role allows'),
    'security:read': _l("Your account's security settings (not given to apps here)"),
    'security:write': _l("Change your account's security settings (not given to apps here)"),
    GPODDER_SCOPE: _l('Sync your podcast subscriptions and listening (an app password)'),
    # modern UI P6: the theme customizer's
    'tokens': _l('Read and change the themes you may edit: your own, your profile\'s, your communities\', and, '
                 'for an admin, the site\'s'),
    'tokens:read': _l('Read the themes you may edit'),
    'tokens:write': _l('Change, publish and preview the themes you may edit'),
}
APP_PASSWORD_NAME_MAX = 50


def _framed_never(response):
    response.headers['X-Frame-Options'] = 'DENY'
    policy = response.headers.get('Content-Security-Policy')
    response.headers['Content-Security-Policy'] = f"{policy}; frame-ancestors 'none'" if policy \
        else "frame-ancestors 'none'"
    return response


def _page(template, status=200, **context):
    """An OAuth page: in the site's theme, framed by nobody, kept by no cache (one may hold a code)."""
    response = _framed_never(make_response(render_template(template, **context), status))
    response.headers['Cache-Control'] = 'no-store'
    return response


def _registered_redirect(uri: str | None) -> bool:
    """Whether an error may be sent to `uri`: one the app named in this request registered, and not OOB. Authlib
    attaches only a checked redirect to an error; this does not rely on it."""
    if not uri or uri == OOB:
        return False
    registered = OAuthApp.query.filter_by(client_id=request.args.get('client_id')).first()
    return registered is not None and registered.check_redirect_uri(uri)


def _issuer() -> str:
    """This authorization server's name, of the domain asked (RFC 8414 §2)."""
    return domain_base_url(current_storefront()) + '/'


def _naming_issuer(response):
    """The answer sent to the app, with `iss` saying which server gave it (RFC 9207). Without it, a server that sends
    the person on to this one's consent page is sent the code by the app, which cannot tell (RFC 9700 §4.4)."""
    response.headers['Location'] = add_params_to_uri(response.headers['Location'], [('iss', _issuer())])
    return response


@bp.route('/oauth/authorize', methods=['GET', 'POST'])
@login_required(csrf=True)
def authorize():
    """The person, signed in, allows or denies the app what it asks for. Until the app and its redirect check out,
    an error is shown here and nobody is sent anywhere."""
    try:
        grant = server.get_consent_grant(end_user=current_user)
    except OAuth2Error as error:
        if _registered_redirect(error.redirect_uri):
            return _naming_issuer(server.handle_error_response(None, error))
        status = 503 if isinstance(error, TemporarilyUnavailable) else 400   # a client's document, not fetched now
        return _page('oauth/error.html', status, error=error.description or error.error)
    if request.method == 'POST':
        allowed = 'approve' in request.form
        response = server.create_authorization_response(grant_user=current_user if allowed else None, grant=grant)
        if grant.redirect_uri != OOB:
            return _naming_issuer(response)
        code = parse_qs(urlsplit(response.headers['Location']).query).get('code', [None])[0]
        return _page('oauth/oob.html', code=code, app=grant.client)
    withheld = not admin_scopes.may_hold(current_user)   # admin scopes asked by someone not holding their role
    # a scope with no label of its own is shown by its code alone, not twice
    scopes = [(name, SCOPE_LABELS.get(name), withheld and is_admin(name)) for name in grant.request.scope.split()]
    role = admin_scopes.admin_role()
    return _page('oauth/authorize.html', app=grant.client, scopes=scopes, user=current_user,
                 admin_role=role.name if role is not None else None,
                 client_host=urlsplit(grant.client.client_id).hostname)   # shown for a metadata-document client


@bp.route('/oauth/token', methods=['POST'])
@limiter.limit('60 per 5 minutes;1000 per day', methods=['POST'])
def issue_token():
    """A code, a refresh token or the app's own credentials, for an access token (Authlib answers the errors)."""
    return server.create_token_response()


@bp.route('/oauth/revoke', methods=['POST'])
@limiter.limit('60 per 5 minutes;1000 per day', methods=['POST'])
def revoke_token():
    return server.create_endpoint_response('revocation')


@bp.route('/.well-known/oauth-authorization-server')
def authorization_server_metadata():
    """RFC 8414, as Mastodon 4.3+ publishes it, for the domain asked."""
    base = domain_base_url(current_storefront())
    return jsonify({
        'issuer': _issuer(),
        'authorization_response_iss_parameter_supported': True,   # RFC 9207
        'authorization_endpoint': base + url_for('oauth_server.authorize'),
        'token_endpoint': base + url_for('oauth_server.issue_token'),
        'revocation_endpoint': base + url_for('oauth_server.revoke_token'),
        'app_registration_endpoint': base + url_for('oauth_server.register_app'),
        'scopes_supported': sorted(SCOPES),
        'response_types_supported': ['code'],
        'response_modes_supported': ['query'],
        'code_challenge_methods_supported': ['S256'],
        'grant_types_supported': ['authorization_code', 'refresh_token', 'client_credentials'],
        'token_endpoint_auth_methods_supported': ['client_secret_basic', 'client_secret_post', 'none'],
        'client_id_metadata_document_supported': True,   # app.oauth_server.cimd
    })


@bp.route('/user/settings/apps')
@login_required(csrf=True)
def authorised_apps():
    """The apps this person has allowed, and a button to take each one's access back."""
    return render_template('user/oauth_apps.html', title=_l('Authorised apps'), user=current_user,
                           apps=tokens.authorised_apps(current_user), scope_labels=SCOPE_LABELS)


@bp.route('/user/settings/apps/passwords', methods=['POST'])
@login_required(csrf=True)
def new_app_password():
    """An app password for gpodder sync (plan W4, ruling G1), named by the person and shown on this answer alone."""
    name = (request.form.get('name') or '').strip()
    if not name or len(name) > APP_PASSWORD_NAME_MAX:
        abort(400, description=_l('An app password needs a name of up to %(max)d characters',
                                  max=APP_PASSWORD_NAME_MAX))
    password = tokens.issue_app_password(current_user, name)
    response = make_response(render_template('user/oauth_apps.html', title=_l('Authorised apps'), user=current_user,
                                             apps=tokens.authorised_apps(current_user), scope_labels=SCOPE_LABELS,
                                             new_password=password, new_password_name=name,
                                             server=storefront_url()))
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/user/settings/apps/<int:app_id>/revoke', methods=['POST'])
@login_required(csrf=True)
def revoke_app(app_id):
    tokens.revoke_app_for(current_user, app_id)
    return redirect(url_for('oauth_server.authorised_apps'))
