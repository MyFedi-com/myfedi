from functools import wraps
from datetime import datetime

from flask import abort, flash, g, jsonify, make_response, redirect, request, url_for, current_app, session
from flask_babel import _
from flask_login import current_user, login_user, logout_user
from sqlalchemy import func

from app.extensions import db, limiter, oauth
from app.auth import bp
from app.auth.forms import ADDRESS_REFUSED, ChangeEmailForm, LoginForm, RegisterByMastodonForm, RegistrationForm, ResetPasswordForm, \
    ResetPasswordRequestForm, ResendEmailForm, TotpLoginForm
from app.auth.oauth_util import (
    handle_oauth_authorize,
    email_already_registered,
    finalize_user_login,
    initialize_new_user,
    refuse_new_oauth_account,
    refuse_banned_visitor,
)
from app.storefront import current_storefront, paid_registration, signup_open_to
from app.referral import normalise_code, referral_mode_on
from app.auth.util import (
    give_new_address,
    new_address_in,
    oauth_on_this_domain,
    handle_abandoned_open_instance,
    process_login,
    process_registration_form,
    register_on_paid_domain,
    redirect_next_page,
    render_login_form,
    render_registration_form,
    handle_banned_user,
    get_country,
    random_token,
    finish_totp_login,
    confirm_email,
    password_reset_requested,
    reset_address_allowed,
    verification_resent,
    totp_matched,
)
from app.email import send_registration_approved_email
from app.models import User
from app.onion import clearnet_only, is_onion_request
from app.onion_guard import WAIT_MIN_AGE, onion_proof_refused, onion_wait_form, onion_wait_target, proof_asked
from app.shared.sign_up_blocks import user_email_blocked
from app.shared.tasks import task_selector
from app.utils import (
    create_captcha,
    registration_check,
    render_template,
    login_required,
    ip_address,
    user_ip_banned,
    user_cookie_banned,
)


def provider_configured(name: str) -> bool:
    return oauth.create_client(name) is not None


def oauth_provider(name: str):
    """A route of the social login provider `name`: a 404 where it is not configured. A provider is registered only
    when its client id is set (app/__init__.py), and reaching an unregistered one raised AttributeError, a 500 to
    anyone who asked (fuzz-routes finding, 2026-11-13)."""
    def decorator(view):
        @wraps(view)
        def guarded(*args, **kwargs):
            if not provider_configured(name) or not oauth_on_this_domain(name):
                abort(404)
            return view(*args, **kwargs)
        return guarded
    return decorator


@bp.route("/login", methods=["GET", "POST"])
@limiter.limit("300 per day;10 per 5 minutes", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect_next_page()

    form = LoginForm()
    # Onion only: the proof-of-work (or wait token) first, before anything that looks the account up or counts
    if request.method == "POST" and not onion_proof_refused(form) and form.validate_on_submit():
        return process_login(form)

    return render_login_form(form)


@bp.route("/login/totp", methods=["GET", "POST"])
@limiter.limit("300 per day;10 per 5 minutes", methods=["GET", "POST"])
def totp_login():
    user_id = session.get('totp_login_user_id')
    if not user_id:
        return redirect(url_for('auth.login'))
    user = db.session.get(User, user_id)
    if user is None or user.deleted or user.banned or user.totp_secrets.count() == 0:
        session.pop('totp_login_user_id', None)
        return redirect(url_for('auth.login'))

    form = TotpLoginForm()
    if form.validate_on_submit():
        if totp_matched(user, form.code.data.strip()):   # the API's logins ask the same (app.lemmy.site)
            session.pop('totp_login_user_id', None)
            return finish_totp_login(user, form.trust_device.data)
        flash(_('Invalid code, please try again.'), 'error')

    return render_template('auth/totp_login.html', title=_('Two-factor authentication'), form=form)


@bp.route('/logout')
def logout():
    logout_user()
    response = make_response(redirect(url_for('main.index')))
    response.set_cookie('low_bandwidth', '0', expires=datetime(year=2099, month=12, day=30))
    return response


@bp.route("/register", methods=["GET", "POST"])
@limiter.limit("300 per day;10 per 5 minutes", methods=["POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("main.index"))

    handle_abandoned_open_instance()

    form = RegistrationForm()
    if paid_registration(current_storefront()):
        return register_on_paid_domain(form)
    referral = referral_mode_on(g.site)
    if referral and request.method == 'GET' and normalise_code(request.args.get('ref')):
        # A referral link: the code fills the answer, and is kept for an OAuth signup started from this page (RC5)
        session['referral_code'] = form.question.data = normalise_code(request.args.get('ref'))
    # this domain's accounts are made by staff, not by sign-up -- unless a referral code opens it (RC11, RC11a). A
    # Closed mode is closed here (MT6): the template hides the form; a direct POST gets the same refusal
    if not signup_open_to(current_storefront(), referral):
        return render_registration_form(form)
    if g.site.tos_url is None or not g.site.tos_url.strip():
        del form.terms
    if g.site.registration_mode == 'Open':
        del form.question
    # The proof (onion, or where the admin picked it) first, before the form's validators look the name and email up
    if request.method == "POST" and not onion_proof_refused(form, 'register') and form.validate_on_submit():
        return process_registration_form(form)

    return render_registration_form(form)


@bp.route('/onion_wait', methods=['GET'])
@limiter.limit("300 per day;10 per 5 minutes", methods=["GET"])
def onion_wait():
    """The no-JavaScript wait step for the onion login and registration forms (spec 3.7a A), and for the clearnet
    registration form where the admin picked the proof-of-work (usability A11)."""
    if not proof_asked(onion_wait_form()):
        abort(404)
    return render_template('auth/onion_wait.html', title=_('One moment'), target=onion_wait_target(),
                           seconds=WAIT_MIN_AGE)


@bp.route('/captcha', methods=['GET'])
@limiter.limit("300 per day;10 per 5 minutes", methods=["GET"])
def new_captcha():
    """A fresh registration captcha for the form's "New code" button (usability A11): its uuid, image and audio as
    data URIs, not cached. 404 wherever registration asks for no image."""
    if current_user.is_authenticated or registration_check() != 'image':
        abort(404)
    response = jsonify(create_captcha())
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/please_wait', methods=['GET'])
def please_wait():
    return render_template('auth/please_wait.html', title=_('Account under review'))


@bp.route('/not_trustworthy', methods=['GET'])
def not_trustworthy():
    return render_template('generic_message.html', title=_('Sorry'), message=_('You are not able to do this action due to being a very new account or because of a low reputation.'))


@bp.route('/check_email', methods=['GET'])
def check_email():
    return render_template('auth/check_email.html', title=_('Check your email'))


@bp.route('/resend_email', methods=['GET', 'POST'])
@limiter.limit("300 per day;10 per 5 minutes", methods=['POST'])
def resend_email():
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))
    form = ResendEmailForm()
    if form.validate_on_submit():
        # D1129: the same answer whether or not an account has the address (verification_resent sends to it if one
        # does), as `reset_password_request` next door answers
        try:
            verification_resent(form.email.data)
            flash(_("If an account exists, a link has been sent"))
            return redirect(url_for('auth.check_email'))
        except Exception:
            flash(_("Problem sending email, please contact the administrator for support"), 'warning')
            return redirect(url_for('auth.resend_email'))
    
    return render_template('auth/resend_email_request.html', title=_('Resend verification email'), form=form)


@bp.route('/reset_password_request', methods=['GET', 'POST'])
@limiter.limit("300 per day;10 per 5 minutes", methods=['POST'])
def reset_password_request():
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))
    form = ResetPasswordRequestForm()
    if form.validate_on_submit():
        form.email.data = form.email.data.strip()
        if not reset_address_allowed(form.email.data):
            flash(_('Sorry, you cannot use that email address.'), 'error')
        else:
            password_reset_requested(form.email.data)   # Lemmy's password_reset asks the same (app.lemmy)
            # one answer, whether or not an account has the address: the message, its colour and the page it is on
            flash(_('If an account exists, a link has been sent.'))
            return redirect(url_for('auth.login'))
    return render_template('auth/reset_password_request.html', title=_('Reset Password'), form=form)


@bp.route('/reset_password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))
    user = User.verify_reset_password_token(token)
    if not user:
        return redirect(url_for('main.index'))
    form = ResetPasswordForm()
    if form.validate_on_submit():
        user.set_password(form.password.data)
        db.session.commit()
        flash(_('Your password has been reset. Please use it to log in with user name of %(name)s.', name=user.user_name))
        return redirect(url_for('auth.login'))
    return render_template('auth/reset_password.html', form=form)


@bp.route('/verify_email/<token>')
def verify_email(token):
    # D1165. `if token != '':` wrapped this whole body, and nothing else --
    # no else arm, so had it ever been false the view would have returned
    # None: `TypeError: The view function ... did not return a valid
    # response`. It never was: Flask's default converter does not match an
    # empty path segment, so `/verify_email/` is a 404 and `token` is never
    # the empty string here.
    # An account that hasn't paid has been sent no link, and nothing a link does should happen to it (plan S13)
    user = User.query.filter_by(verification_token=token, registration_pending_since=None).first()
    if user is not None:
        if user.banned:
            flash(_('You have been banned.'), 'error')
            return redirect(url_for('main.index'))
        if user.verified:  # guard against users double-clicking the link in the email
            flash(_('Thank you for verifying your email address.'))
            return redirect(url_for('auth.login'))
        confirm_email(user)   # Lemmy's verify_email does the same (app.lemmy)
        flash(_('Thank you for verifying your email address.'))
    else:
        flash(_('Email address validation failed.'), 'error')
        return redirect(url_for('main.index'))

    if user.waiting_for_approval():
        return redirect(url_for('auth.please_wait'))
    else:
        # Two things need to happen - email verification and (usually) admin approval.
        if g.site.registration_mode == 'RequireApplication':
            send_registration_approved_email(user)
        else:
            ...
            # send_welcome_email(user) #not written yet

        login_user(user, remember=True)
        if user.finished_onboarding:
            return redirect(url_for('main.index'))
        else:
            return redirect(url_for('auth.filter_selection'))


@bp.route('/change_email/<token>', methods=['GET', 'POST'])
@login_required
def change_email(token):
    """The link sent to a new address (request_new_address). Signed in only, and asked first: whoever reads mail at a
    mistyped address can do nothing with the link, nor have the member change it by luring them to it."""
    address = new_address_in(current_user, token)
    form = ChangeEmailForm()
    if address is None:
        flash(_('Email address validation failed.'), 'error')
    elif form.validate_on_submit():
        give_new_address(current_user, address)
        flash(_('Thank you for verifying your email address.'))
    else:
        return render_template('generic_form.html', form=form, title=_('Change your email address?'),
                               message=_('Your account %(name)s will use %(address)s from now on. Password resets go '
                                         'there too, so continue only if this address is yours.',
                                         name=current_user.user_name, address=address))
    return redirect(url_for('user.edit_profile', actor=current_user.link()))


@bp.route('/validation_required')
def validation_required():
    return render_template('auth/validation_required.html')


@bp.route('/permission_denied')
def permission_denied():
    return render_template('auth/permission_denied.html')


@bp.route("/google_login")
@oauth_provider('google')
@clearnet_only('auth.login')
def google_login():
    # If user is already logged in, redirect to connect route
    if current_user.is_authenticated:
        return redirect(url_for('auth.google_connect'))
    return oauth.google.authorize_redirect(redirect_uri=url_for('auth.google_authorize', _external=True))


@bp.route("/google_connect")
@oauth_provider('google')
@clearnet_only('user.connect_oauth')
@login_required
def google_connect():
    return oauth.google.authorize_redirect(redirect_uri=url_for('auth.google_connect_callback', _external=True))


@bp.route("/google_authorize")
@oauth_provider('google')
@clearnet_only('auth.login')
def google_authorize():
    return handle_oauth_authorize(
        provider='google',
        user_info_endpoint='oauth2/v2/userinfo',
        oauth_id_key='google_oauth_id'
    )


@bp.route("/google_connect_callback")
@oauth_provider('google')
@clearnet_only('user.connect_oauth')
@login_required
def google_connect_callback():
    try:
        token = oauth.google.authorize_access_token()
        resp = oauth.google.get('oauth2/v2/userinfo', token=token)
        user_info = resp.json()

        # Check if this OAuth ID is already connected to another account
        existing_user = User.query.filter_by(google_oauth_id=user_info['id']).first()
        if existing_user and existing_user.id != current_user.id:
            flash(_('This Google account is already connected to another user.'), 'error')
            return redirect(url_for('user.connect_oauth'))

        # Connect the OAuth ID to the current user
        current_user.google_oauth_id = user_info['id']
        db.session.commit()

        flash(_('Your Google account has been connected successfully.'), 'success')
        return redirect(url_for('user.connect_oauth'))
    except Exception as e:
        # D1136. This used to put `str(e)` in front of the person. The
        # exception comes from the OAuth client, and its text carries
        # whatever the library chose to put there -- a token, a URL with a
        # code in it, an internal address. Measured: a flash reading
        # `Failed to connect Google account: token secret=abc123 leaked`.
        # The detail belongs in the log, where the operator can see it and
        # the visitor cannot.
        current_app.logger.warning('Google OAuth connect failed: %s', e)
        flash(_('Failed to connect Google account. Please try again.'), 'error')
        return redirect(url_for('user.connect_oauth'))


@bp.route("/mastodon_login")
@oauth_provider('mastodon')
@clearnet_only('auth.login')
def mastodon_login():
    # If user is already logged in, redirect to the connect route
    if current_user.is_authenticated:
        return redirect(url_for('auth.mastodon_connect'))
    return oauth.mastodon.authorize_redirect(redirect_uri=url_for('auth.mastodon_authorize', _external=True))


@bp.route("/mastodon_authorize", methods=["GET", "POST"])
@oauth_provider('mastodon')
@clearnet_only('auth.login')
def mastodon_authorize():
    oauth_id_key = 'mastodon_oauth_id'
    form = RegisterByMastodonForm()
    if session.get("user_info") is not None:
        if request.method == "POST" and form.validate_on_submit():
            # User is submitting the registration form after OAuth authorization
            user_info = session["user_info"]
            session.pop("user_info", None)
            user = User.query.filter_by(**{oauth_id_key: user_info['id']}).first()
            ip = ip_address()
            country = get_country(ip, user=user)
            if user:
                if not user.is_ban_exempt() and (user.banned or user_ip_banned() or user_cookie_banned()):
                    return handle_banned_user(user, ip)
                elif user.login_disabled or user_email_blocked(user):   # an admin's disable or address block
                    flash(_('Your login has been disabled.'), 'error')
                    return redirect(url_for('auth.login'))
                elif user.deleted:
                    flash(_('This account has been deleted.'), 'error')
                    return redirect(url_for('auth.login'))
                else:
                    # User already exists, finalize login
                    return finalize_user_login(user, None, ip, country)
            else:
                refusal = refuse_banned_visitor(form.email.data)  # D1142
                if refusal is not None:
                    return refusal
                email = form.email.data.strip()
                if email_already_registered(email):  # D1141
                    session["user_info"] = user_info  # they get another try
                    form.email.errors.append(str(ADDRESS_REFUSED))
                    return render_template('auth/mastodon_authorize.html',
                                           form=form, user_info=user_info)
                refusal = refuse_new_oauth_account()
                if refusal is not None:
                    return refusal
                username = user_info['username']
                # New user registration
                user = initialize_new_user(
                    email, username, oauth_id_key, user_info, ip, country
                )
                if (
                    g.site.registration_mode == "RequireApplication"
                    and g.site.application_question
                ):
                    task_selector(
                        "check_application",
                        application_id=user.registration_application.id,
                    )
                    return redirect(url_for("auth.please_wait"))
                return redirect_next_page() if user.finished_onboarding else redirect(url_for('auth.filter_selection'))
        elif request.method == "POST":
            # D1141's other half. A POST that does not validate used to fall
            # through to `handle_oauth_authorize`, which asks the provider for
            # a token it has already spent -- so a visitor whose email was
            # refused was told "Login failed due to a problem with the OAuth
            # server" instead of being shown what was wrong with the form.
            return render_template('auth/mastodon_authorize.html', form=form,
                                   user_info=session["user_info"])

    return handle_oauth_authorize(
        provider='mastodon',
        user_info_endpoint='accounts/verify_credentials',
        oauth_id_key=oauth_id_key,
        form_class=RegisterByMastodonForm
    )


@bp.route("/mastodon_connect")
@oauth_provider('mastodon')
@clearnet_only('user.connect_oauth')
@login_required
def mastodon_connect():
    # D1135. `google_connect`, `discord_connect` and both of their callbacks
    # carry `@login_required`; these two did not. Connecting an account to
    # `current_user` is meaningless without one, and the anonymous caller got
    # as far as being redirected to the remote instance -- a real
    # authorization burned on a flow that can only fail. Measured:
    # `PROBE au1 anonymous /auth/mastodon_connect: 200`, against 302 to the
    # login page for all four siblings. Fact 478 again.
    return oauth.mastodon.authorize_redirect(redirect_uri=url_for('auth.mastodon_connect_callback', _external=True))


@bp.route("/mastodon_connect_callback")
@oauth_provider('mastodon')
@clearnet_only('user.connect_oauth')
@login_required
def mastodon_connect_callback():
    """
    Callback route for Mastodon OAuth connection.
    This is used when a user is already logged in and wants to connect their Mastodon account.
    """
    try:
        token = oauth.mastodon.authorize_access_token()
        resp = oauth.mastodon.get('accounts/verify_credentials', token=token)
        user_info = resp.json()

        # Check if this OAuth ID is already connected to another account
        existing_user = User.query.filter_by(mastodon_oauth_id=user_info['id']).first()
        if existing_user and existing_user.id != current_user.id:
            flash(_('This Mastodon account is already connected to another user.'), 'error')
            return redirect(url_for('user.connect_oauth'))

        # Connect the OAuth ID to the current user
        current_user.mastodon_oauth_id = user_info['id']
        db.session.commit()

        flash(_('Your Mastodon account has been connected successfully.'), 'success')
        return redirect(url_for('user.connect_oauth'))
    except Exception as e:
        # D1136. This used to put `str(e)` in front of the person. The
        # exception comes from the OAuth client, and its text carries
        # whatever the library chose to put there -- a token, a URL with a
        # code in it, an internal address. Measured: a flash reading
        # `Failed to connect Mastodon account: token secret=abc123 leaked`.
        # The detail belongs in the log, where the operator can see it and
        # the visitor cannot.
        current_app.logger.warning('Mastodon OAuth connect failed: %s', e)
        flash(_('Failed to connect Mastodon account. Please try again.'), 'error')
        return redirect(url_for('user.connect_oauth'))


@bp.route("/discord_login")
@oauth_provider('discord')
@clearnet_only('auth.login')
def discord_login():
    # If user is already logged in, redirect to connect route
    if current_user.is_authenticated:
        return redirect(url_for('auth.discord_connect'))
    return oauth.discord.authorize_redirect(redirect_uri=url_for('auth.discord_authorize', _external=True))


@bp.route("/discord_connect")
@oauth_provider('discord')
@clearnet_only('user.connect_oauth')
@login_required
def discord_connect():
    return oauth.discord.authorize_redirect(redirect_uri=url_for('auth.discord_connect_callback', _external=True))


@bp.route("/discord_authorize")
@oauth_provider('discord')
@clearnet_only('auth.login')
def discord_authorize():
    return handle_oauth_authorize(
        provider="discord",
        user_info_endpoint="users/@me",
        oauth_id_key="discord_oauth_id",
    )


@bp.route("/discord_connect_callback")
@oauth_provider('discord')
@clearnet_only('user.connect_oauth')
@login_required
def discord_connect_callback():
    try:
        token = oauth.discord.authorize_access_token()
        resp = oauth.discord.get("users/@me", token=token)
        user_info = resp.json()

        # Check if this OAuth ID is already connected to another account
        existing_user = User.query.filter_by(discord_oauth_id=user_info['id']).first()
        if existing_user and existing_user.id != current_user.id:
            flash(_('This Discord account is already connected to another user.'), 'error')
            return redirect(url_for('user.connect_oauth'))

        # Connect the OAuth ID to the current user
        current_user.discord_oauth_id = user_info['id']
        db.session.commit()

        flash(_('Your Discord account has been connected successfully.'), 'success')
        return redirect(url_for('user.connect_oauth'))
    except Exception as e:
        # D1136. This used to put `str(e)` in front of the person. The
        # exception comes from the OAuth client, and its text carries
        # whatever the library chose to put there -- a token, a URL with a
        # code in it, an internal address. Measured: a flash reading
        # `Failed to connect Discord account: token secret=abc123 leaked`.
        # The detail belongs in the log, where the operator can see it and
        # the visitor cannot.
        current_app.logger.warning('Discord OAuth connect failed: %s', e)
        flash(_('Failed to connect Discord account. Please try again.'), 'error')
        return redirect(url_for('user.connect_oauth'))
