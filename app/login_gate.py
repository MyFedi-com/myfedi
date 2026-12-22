"""One gate in front of every view on a storefront that requires login to browse (spec M11, plan S1-S3).

A logged-out request is refused unless its endpoint is listed here. Denying by default is the point: a decorator on each
route left all of /api/alpha open to anybody on a private instance, because nothing told a route that was meant to be
open from one that had been forgotten. A new route is private until somebody lists it.

An ActivityPub Accept header opens nothing outside the federation endpoints: anybody can send that header.
"""
from flask import abort, current_app, flash, jsonify, redirect, request, url_for
from flask_babel import _
from flask_login import current_user

from app.storefront import current_storefront
from app.utils import authorise_api_user, is_activitypub_request, login_redirect, login_required_here
from app.preview_cookies import ENVIRON

# Open on every storefront: what somebody needs in order to join, log in or read what they'd be joining, and what isn't a
# reader at all (a provider's webhook, a health check, a signed media URL, an inbox's signed POST).
OPEN = frozenset({
    'static', 'bootstrap.static', 'onion_media.onion_media',
    'c2s_video.c2s_video',   # a reader's player, with no session: the signed address is its gate (C2S video copies V3)
    'custom_themes.stylesheet', 'custom_themes.script', 'custom_themes.theme_file',   # the login page's own theme, as static files are
    # a customizer's preview: its signature is its gate (app.tokens.preview), and the page it renders passes this gate
    # as nobody only in its nested request (modern UI P8)
    'tokens.preview', 'tokens.preview_css', 'tokens.preview_compile', 'tokens.preview_domain_css',
    'tokens.preview_asset',
    # the token set format, which a customizer fetches with no session before it can build its editor: a description of
    # the format alone, the same on every domain, naming nothing of the site or its members
    'tokens.schema',
    'auth.login', 'auth.logout', 'auth.register', 'auth.resend_email', 'auth.reset_password_request', 'auth.reset_password',
    'auth.verify_email', 'auth.check_email', 'auth.please_wait', 'auth.not_trustworthy', 'auth.onion_wait', 'auth.new_captcha',
    'auth.validation_required', 'auth.permission_denied', 'auth.passkey_options', 'auth.passkey_verification',
    'auth.google_login', 'auth.google_authorize', 'auth.mastodon_login', 'auth.mastodon_authorize', 'auth.discord_login',
    'auth.discord_authorize', 'auth.onboarding_instance_chooser',
    'main.sitemap',   # on a members-only domain it lists only what a logged-out reader may open
    'main.login', 'main.about_page', 'main.privacy', 'main.robots', 'main.security', 'main.rsl', 'main.health', 'main.health2',
    'main.honey_pot', 'main.content_warning', 'main.anoobis', 'main.anoobis_pass', 'main.usage_script', 'main.bot_challenge_result', 'main.service_worker', 'main.favicon',
    'main.static_manifest', 'main.receive_webhook',
    'main.index_rss',   # refuses a logged-out reader itself, with the 404 a feed reader expects
    'user.user_newsletter_unsubscribe', 'user.user_email_notifs_unsubscribe',   # an emailed link, with its own token
    'payments.payment_webhook', 'payments.stripe_webhook', 'payments.result', 'payments.result_before_this_release',
    # What a connected account's service fetches itself, with no session: a post's picture, at a signed address that
    # lasts an hour, and the documents that name this site to Bluesky, which are public
    'user.instagram_media', 'user.bluesky_client_metadata', 'user.bluesky_jwks',
    'activitypub.shared_inbox',
    # What an app needs to show a login form, and to log in
    'Site.get_alpha_site', 'Site.get_alpha_site_version', 'Site.get_alpha_site_instance_chooser',
    'Site.get_alpha_site_instance_chooser_search', 'User.post_alpha_user_login', 'User.post_alpha_user_register',
    'User.get_alpha_user_get_captcha', 'User.post_alpha_user_verify_credentials',
    # What an OAuth app calls before anyone is signed in, or to end a token
    'oauth_server.register_app', 'oauth_server.issue_token', 'oauth_server.revoke_token',
    'oauth_server.authorization_server_metadata',
    # PeerTube's: the instance an app is added by, its local client, and the password login (spec
    # 2026-11-09-peertube-login-design §4)
    'peertube.config', 'peertube.config_about', 'peertube.server_translations', 'peertube.oauth_client_local', 'peertube.issue_token',
    # and its sign-up, the emailed check and a password reset, as the web's pages are open (spec
    # 2026-11-30-peertube-pixelfed-completion §3.1)
    'peertube.register', 'peertube.request_registration', 'peertube.ask_send_verify_email', 'peertube.verify_user_email',
    'peertube.verify_registration_email', 'peertube.ask_reset_password',
    # Lemmy's site document, which other servers read too (a local-only domain answers it 404), and its login, for
    # Jerboa (spec 2026-11-10-lemmy-v3-design §2)
    'lemmy.site_document', 'lemmy.login',
    # and signing up, a password reset and the emailed check, which the web's own pages serve logged out (W3b)
    'lemmy.register', 'lemmy.get_captcha', 'lemmy.password_reset', 'lemmy.password_change', 'lemmy.verify_email',
    # and Lemmy 1.0's of each (spec 2026-11-30-lemmy-v4-design §6), with the emailed check sent again, as the web's
    # resend page is open
    'lemmy_v4.site', 'lemmy_v4.login', 'lemmy_v4.register', 'lemmy_v4.get_captcha', 'lemmy_v4.password_reset',
    'lemmy_v4.password_change', 'lemmy_v4.verify_email', 'lemmy_v4.resend_verification_email',
    # Pixelfed's server configuration, which its app reads before anyone signs in (plan W1.4a)
    'mastodon.pixelfed_app_config', 'mastodon.pixelfed_health_check',   # and its health check, as main.health
    # Mastodon's about, privacy and terms documents, sign-up and the emailed check sent again, as the web's about,
    # privacy, register and resend pages are open (each still checks its own token: app.oauth_server.protect)
    'mastodon.extended_description', 'mastodon.privacy_policy', 'mastodon.terms_of_service',
    'mastodon.terms_of_service_on', 'mastodon.register', 'mastodon.resend_confirmation',
    # Pixelfed's in-app sign-up, its web step and its API (R5): open where the web's sign-up form is
    'main.app_signup_code', 'mastodon.app_code_verify', 'mastodon.onboarding',
    # its pre-flight and admin invite checks (referral codes), as the web's register page is open
    'mastodon.in_app_preflight', 'mastodon.invite_verify', 'mastodon.invite_username_check',
    'mastodon.invite_email_check',
})

# Open where the storefront federates, as other servers read them with no account. Each view that also serves a browser
# has its own check for that. A domain that doesn't federate has nothing to say to another server.
FEDERATION_BLUEPRINT = 'activitypub'
# The federation endpoints a browser also opens: each hands a browser to a page with its own check, which also knows a
# name nobody holds. Anything else on a domain that doesn't federate gets a 404.
FEDERATION_PAGES = frozenset({'activitypub.post_ap', 'activitypub.post_ap2', 'activitypub.post_nice', 'activitypub.comment_ap',
                              'activitypub.community_profile', 'activitypub.user_profile', 'activitypub.feed_profile'})
FEDERATION = frozenset({'main.instance_actor', 'main.instance_actor_outbox', 'main.site_outbox', 'main.jpeg_rendition'})
AP_DOCUMENTS = frozenset({'main.index', 'main.list_feeds'})   # pages that answer ActivityPub with a document for other servers


# What a member whose subscription has lapsed may still do: renew, take their settings, leave (M12, plan S20)
LAPSED_OPEN = frozenset({
    'static', 'bootstrap.static', 'custom_themes.stylesheet', 'custom_themes.script', 'custom_themes.theme_file', 'auth.logout', 'user.user_settings_import_export', 'user.delete_account',
    'payments.donations', 'payments.subscription', 'payments.checkout', 'payments.redeem', 'payments.clear_code', 'payments.cancel',
    'payments.billing', 'payments.result',
    'payments.result_before_this_release', 'payments.payment_webhook', 'payments.stripe_webhook',
})


def refuse_lapsed() -> object | None:
    """before_request, after the one that sets up the site. A token or an RSS reader is refused where each is looked up."""
    if request.endpoint is None or request.endpoint in LAPSED_OPEN or not current_user.is_authenticated \
            or not current_user.access_has_lapsed():
        return None
    if request.path.startswith('/api/'):
        return jsonify(error='access_lapsed'), 403
    if request.headers.get('HX-Request'):
        return '', 403
    flash(_('Your subscription has ended. Renew it to carry on using this site.'), 'warning')
    return redirect(url_for('payments.subscription'))   # Settings -> Subscription (plan 2026-11-16 DM3, DM4)


def _federation_endpoint() -> bool:
    return request.endpoint in FEDERATION or request.endpoint.split('.')[0] == FEDERATION_BLUEPRINT \
        or (request.endpoint in AP_DOCUMENTS and is_activitypub_request())


def _previewing() -> bool:
    """Whether this is a customizer preview's nested request for its owner's page, made only after the preview's
    signature was checked (app.tokens.preview.render). A client cannot set this: request headers reach the environ
    only as HTTP_*."""
    return request.environ.get(ENVIRON) is not None


def _has_own_gate() -> bool:
    """A feed answers 404, and a member's reader gets in with its token, which the view's own decorator decides."""
    return getattr(current_app.view_functions[request.endpoint], 'has_own_login_gate', False)


def _refuse_api_caller() -> object | None:
    try:
        authorise_api_user(request.headers.get('Authorization'))
    except Exception as refusal:   # the one exception authorise_api_user raises for every way a token can be wrong
        return (jsonify(error='access_lapsed'), 403) if str(refusal) == 'access_lapsed' \
            else (jsonify(error='incorrect_login'), 401)
    return None


def refuse_logged_out() -> object | None:
    """before_request. None lets the request through. No endpoint means no route: the 404 handler is also what serves a
    CMS page, which an admin wrote to be read."""
    if request.endpoint is None or request.endpoint in OPEN:
        return None
    if _previewing():
        return None
    federation = _federation_endpoint()
    if current_storefront().federates and federation:
        return None
    if not login_required_here() or current_user.is_authenticated or _has_own_gate():
        return None
    if federation:
        if request.endpoint in FEDERATION_PAGES and not is_activitypub_request():
            return None
        abort(404)   # this domain has nothing to say to another server, and says so as it would for any unknown name
    if request.path.startswith('/api/'):
        return _refuse_api_caller()
    if request.headers.get('HX-Request'):   # htmx swaps a page into a menu on a redirect, and nothing on a 401
        return '', 401
    return login_redirect()
