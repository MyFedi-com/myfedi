from flask_babel import _, lazy_gettext as _l
from flask_wtf import FlaskForm
from sqlalchemy import func
from wtforms import StringField, PasswordField, SubmitField, HiddenField, BooleanField, RadioField, EmailField, \
    TextAreaField, SelectField
from wtforms.validators import ValidationError, DataRequired, Email, EqualTo, Length, Optional

from app.local_names import local_named
from app.models import User, Community, Feed, Blocklist
from app.storefront import current_storefront, paid_registration
from app.utils import MultiCheckboxField, CaptchaField, captcha_enabled, captcha_kind, get_setting
from app.user_names import validate_user_name_charset
from app.form_choices import select_choices


def account_with_address(email: str) -> User | None:
    """The account that has this email address, in any case, one still in use before a deleted one."""
    return User.query.filter(func.lower(User.email) == func.lower(email.strip())).order_by(User.deleted, User.id).first()


# The one answer for an address that may not sign up, whatever the reason (an account has it, an admin blocks it, it is
# a role address): it never says which.
ADDRESS_REFUSED = _l('This email address cannot be registered at this time.')


def tells_taken_address() -> bool:
    """Whether signing up here refuses an address that already has an account (ADDRESS_REFUSED). Not where the address is checked by email:
    there the sign-up looks like any other, and the address's holder is told by email (app.auth.util.create_new_user),
    so nobody learns which addresses have accounts. Without that check a new account is usable at once, and on a paid
    domain it is paid for first, so there the form has to refuse it."""
    return not get_setting('email_verification', True) or paid_registration(current_storefront())


class LoginForm(FlaskForm):
    user_name = StringField(_l('User name'), validators=[DataRequired()], render_kw={'autofocus': True,
                                                                                     'autocomplete': 'username',
                                                                                     'placeholder': _l('or email')})
    password = PasswordField(_l('Password'), validators=[DataRequired(), Length(min=8, max=129)],
                             render_kw={'title': _l('Minimum length 8, maximum 128')})
    low_bandwidth_mode = BooleanField(_l('Low bandwidth mode'))
    timezone = HiddenField(render_kw={'id': 'timezone'})
    # Onion only (app/onion_guard.py, prepare_onion_proof and onion_proof_refused): rendered and read only there
    pow_token = HiddenField()
    pow_nonce = HiddenField()
    wait_token = HiddenField()
    submit = SubmitField(_l('Log In'))


class TotpLoginForm(FlaskForm):
    code = StringField(_l('Authentication code'), validators=[DataRequired(), Length(min=6, max=6)],
                       render_kw={'autofocus': True, 'autocomplete': 'one-time-code', 'inputmode': 'numeric',
                                  'placeholder': _l('6-digit code')})
    trust_device = BooleanField(_l('Trust this device'))
    submit = SubmitField(_l('Log In'))


class RegistrationForm(FlaskForm):
    user_name = StringField(_l('User name'), validators=[DataRequired(), Length(min=3, max=50)],
                            render_kw={'autofocus': True, 'autocomplete': 'username'})
    # D1134: the honeypot. Its name means nothing to an autofiller, and the template hides it from people, screen
    # readers and the tab order; a registration that fills it is refused.
    hp_field = StringField(render_kw={'autocomplete': 'off', 'tabindex': '-1', 'aria-hidden': 'true'})
    real_email = EmailField(_l('Email'), validators=[DataRequired(), Email(), Length(min=5, max=255)], render_kw={'autocomplete': 'email'})
    password = PasswordField(_l('Password'), validators=[DataRequired(), Length(min=8, max=129)],
                             render_kw={'autocomplete': 'new-password', 'title': _l('Minimum length 8, maximum 128')})
    password2 = PasswordField(_l('Repeat password'), validators=[DataRequired(), EqualTo('password'), Length(min=8, max=129)],
                              render_kw={'autocomplete': 'new-password', 'title': _l('Minimum length 8, maximum 128')})
    question = TextAreaField(_l('Why would you like to join this site?'), validators=[DataRequired(), Length(min=1, max=512)])
    terms = BooleanField(_l('I agree to the terms of service & privacy policy (see links in footer)'), validators=[DataRequired()])
    # A paid domain's tiers (paid membership plan M3): filled, and checked, by register_on_paid_domain
    tier = RadioField(_l('Tier'), coerce=int, choices=[], validate_choice=False, validators=[Optional()])
    # The same choice as three questions, where the tiers allow it (app/payments/tier_choice.py)
    tier_name = RadioField(_l('Tier'), choices=[], validate_choice=False, validators=[Optional()])
    tier_period = RadioField(_l('Period'), choices=[], validate_choice=False, validators=[Optional()])
    tier_method = RadioField(_l('Method'), choices=[], validate_choice=False, validators=[Optional()])
    captcha = CaptchaField(_l('Enter captcha code below'), validators=[DataRequired()])
    timezone = HiddenField(render_kw={'id': 'timezone'})
    # On the onion, as on LoginForm, and wherever the admin picked the proof-of-work for registration (usability A11)
    pow_token = HiddenField()
    pow_nonce = HiddenField()
    wait_token = HiddenField()

    submit = SubmitField(_l('Register'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not captcha_enabled() or captcha_kind() == 'proof':   # off, or the proof-of-work in its place
            delattr(self, 'captcha')

    def validate_real_email(self, email):
        if tells_taken_address() and account_with_address(email.data) is not None:
            raise ValidationError(ADDRESS_REFUSED)

    def validate_user_name(self, user_name):
        user_name.data = user_name.data.strip()
        if ' ' in user_name.data:
            raise ValidationError(_l('User names cannot contain spaces.'))
        if '@' in user_name.data:
            raise ValidationError(_l('User names cannot contain @.'))

        # Allow alphanumeric characters and underscores (a-z, A-Z, 0-9, _).
        # One rule, shared with the admin user-creation path -- see
        # app/utils.py's validate_user_name_charset.
        validate_user_name_charset(user_name)

        # a name is unique on the domain the account will belong to, the one being registered on
        domain = current_storefront()
        user = User.query.filter(local_named(User, user_name.data.strip(), domain)).first()
        if user is not None:
            if user.deleted:
                raise ValidationError(_l('This username was used in the past and cannot be reused.'))
            else:
                raise ValidationError(_l('An account with this user name already exists.'))

        community = Community.query.filter(local_named(Community, user_name.data.strip(), domain)).first()
        if community is not None:
            raise ValidationError(_l('This name is in use already.'))

        feed = Feed.query.filter(local_named(Feed, user_name.data.strip(), domain)).first()
        if feed is not None:
            raise ValidationError(_('This name is in use already.'))

        blocklist = Blocklist.query.filter(Blocklist.machine_name == user_name.data.strip().lower(), Blocklist.ap_id == None).first()
        if blocklist is not None:
            raise ValidationError(_('This name is in use already.'))

    def validate_password(self, password):
        if not password.data:
            return
        password.data = password.data.strip()
        if password.data == 'password' or password.data == '12345678' or password.data == '1234567890':
            raise ValidationError(_l('This password is too common.'))

        # `>`, not `==`. The `==` this replaces rejected a password of exactly
        # 128 characters -- the maximum the field's own title advertises -- and
        # admitted 129 and 130, so the guard was wrong in both directions at
        # once.
        if len(password.data) > 128:
            raise ValidationError(_l('Maximum password length is 128 characters.'))

        first_char = password.data[0]  # the first character in the string

        all_the_same = True
        # Compare all characters to the first character
        for char in password.data:
            if char != first_char:
                all_the_same = False
        if all_the_same:
            raise ValidationError(_l('This password is not secure.'))

    def filter_user_name(self, user_name):
        if isinstance(user_name, str):
            user_name = user_name.strip()

        return user_name


class ResetPasswordRequestForm(FlaskForm):
    email = EmailField(_l('Email'), validators=[DataRequired(), Email()], render_kw={'autofocus': True})
    submit = SubmitField(_l('Request password reset'))


class ResetPasswordForm(FlaskForm):
    password = PasswordField(_l('Password'), validators=[DataRequired()], render_kw={'autofocus': True})
    password2 = PasswordField(_l('Repeat password'), validators=[DataRequired(), EqualTo('password')])
    submit = SubmitField(_l('Set password'))


class ChangeEmailForm(FlaskForm):
    submit = SubmitField(_l('Yes, use this address'))


class ResendEmailForm(FlaskForm):
    email = EmailField(_l('Email'), validators=[DataRequired(), Email()], render_kw={'autofocus': True})
    submit = SubmitField(_l('Resend verification email'))


class FilterSetupForm(FlaskForm):
    options = [(1, _l('Please make it stop')),
               (0, _l('A little is ok')),
               (-1, _l('Bring it on')),
               ]
    trump_musk_level = RadioField(_l('How tired of Trump and Musk news are you?'), choices=select_choices(options), default=1, coerce=int,
                                  render_kw={'class': 'form-select'})
    hide_type_choices = [(0, _l('Show')),
                         (1, _l('Hide completely')),
                         (2, _l('Blur thumbnail')),
                         (3, _l('Make post semi-transparent'))]
    ai_hide_type_choices = [(0, _l('Show')),
                         (1, _l('Hide completely')),
                         (2, _l('Label as AI')),
                         (3, _l('Make post semi-transparent'))]
    ignore_bots = SelectField(_l('Posts by bots'), choices=select_choices(hide_type_choices),
                              default=0, coerce=int, render_kw={'class': 'form-select'})
    ignore_reposters = SelectField(_l('Posts by reposters'), choices=select_choices(hide_type_choices),
                                   default=3, coerce=int, render_kw={'class': 'form-select'})
    hide_nsfw = SelectField(_l('NSFW posts'), choices=select_choices(hide_type_choices),
                            default=0, coerce=int, render_kw={'class': 'form-select'})
    hide_nsfl = SelectField(_l('NSFL posts'), choices=select_choices(hide_type_choices),
                            default=1, coerce=int, render_kw={'class': 'form-select'})
    hide_gen_ai = SelectField(_l('AI-generated posts'), choices=select_choices(ai_hide_type_choices),
                            default=1, coerce=int, render_kw={'class': 'form-select'})
    submit = SubmitField(_l('Save'))


class ChooseTopicsForm(FlaskForm):
    chosen_topics = MultiCheckboxField(_l('Choose some topics you are interested in'), coerce=int)
    submit = SubmitField(_l('Choose'))


class RegisterByMastodonForm(FlaskForm):
    email = EmailField(_l('Email'), validators=[DataRequired(), Email()], render_kw={'autofocus': True})
    submit = SubmitField(_l("Set email"))
    # The address is checked in the route rather than here (D1141): this same
    # form is submitted by somebody whose account ALREADY exists, and their
    # own address is not a duplicate.
