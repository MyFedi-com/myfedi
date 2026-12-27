"""The web step of Pixelfed's in-app sign-up (Pixelfed v0.15.2's AppRegisterController::index, store,
resendVerification, resendVerificationStore).

The app opens /i/app-email-verify (or /i/app-email-resend) in a browser, the person gives their address, with the
captcha and application answer the web form asks for, and a code is mailed to it (app.shared.signup_code). Pixelfed
then redirects to its app's `pixelfed://` scheme; this site redirects only to its own pages, so the next page shows
a fixed `pixelfed://verifyEmail` link instead. A 404 where in-app sign-up is not offered
(signup_code.offered), and for someone signed in."""
from urllib.parse import urlencode

from flask import abort, g, request
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user
from flask_wtf import FlaskForm
from wtforms import EmailField, StringField, SubmitField, TextAreaField
from wtforms.validators import DataRequired, Email, Length

from app.main import bp
from app.shared import signup_code
from app.utils import CaptchaField, captcha_enabled, render_template

APP_RETURN = 'pixelfed://verifyEmail'  # Pixelfed's LEGACY_REDIRECT_URI, the one its app listens for
TITLE = _l('Sign up in the app')


class AppSignupForm(FlaskForm):
    """The web step of Pixelfed's in-app sign-up: the address a code is mailed to. It asks for the application answer
    and the image captcha only when the site does."""

    email = EmailField(_l('Email'), validators=[DataRequired(), Email(), Length(min=5, max=255)],
                       filters=[lambda value: value.strip() if isinstance(value, str) else value],
                       render_kw={'autocomplete': 'email'})
    # the web form's honeypot: hidden from people, filled by bots
    hp_field = StringField(render_kw={'autocomplete': 'off', 'tabindex': '-1', 'aria-hidden': 'true'})
    question = TextAreaField(_l('Why would you like to join this site?'),
                             validators=[DataRequired(), Length(min=1, max=512)])
    captcha = CaptchaField(_l('Enter captcha code below'), validators=[DataRequired()])
    submit = SubmitField(_l('Send me a code'))

    def __init__(self, *args, **kwargs):
        """Drops the fields this site does not ask for."""
        super().__init__(*args, **kwargs)
        if not captcha_enabled():  # signup_code.offered() leaves only the image captcha or none
            delattr(self, 'captcha')
        if g.site.registration_mode != 'RequireApplication':
            delattr(self, 'question')


@bp.route('/i/app-email-verify', methods=['GET', 'POST'])
@bp.route('/i/app-email-resend', methods=['GET', 'POST'])
def app_signup_code():
    """The page Pixelfed's app opens to verify an address or to ask for the code again; it mails a code and links back
    into the app. 404 when the site does not offer in-app sign-up, and for anyone signed in."""
    if not signup_code.offered() or current_user.is_authenticated:
        abort(404)
    form = AppSignupForm()
    if request.method == 'GET' and isinstance(request.args.get('email'), str):
        form.email.data = request.args['email'][:255]
    if not form.validate_on_submit():
        return render_template('auth/app_signup.html', title=TITLE, form=form)
    address = signup_code.normalised(form.email.data)
    # the honeypot filled: as the web form, nothing is sent, and the answer does not say so
    if not form.hp_field.data and \
            not signup_code.send_code(address, form.question.data if 'question' in form else None):
        return render_template('auth/app_signup.html', title=TITLE, form=form,
                               refused=_('Too many codes have been sent to this address today. Try again tomorrow.'))
    link = f"{APP_RETURN}?{urlencode({'status': 'success', 'email': address, 'expires_in': signup_code.CODE_SECONDS})}"
    return render_template('auth/app_signup.html', title=TITLE, sent_to=address, app_link=link,
                           minutes=signup_code.CODE_SECONDS // 60)
