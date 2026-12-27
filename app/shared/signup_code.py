"""A sign-up's emailed code: what Pixelfed's in-app sign-up asks for (its AppRegisterController, v0.15.2), from PieFed's
own mailer. One code per address at a time, kept only as an HMAC of it under the app's secret (never the code), for
CODE_SECONDS; checked in constant time; MAX_ATTEMPTS wrong tries end it. Sending is limited per address (MAX_SENDS a
day) and per IP (SEND_LIMIT, stricter than the web form's), checking per IP at the web form's rate (CHECK_LIMIT). It is
offered only where the web's own sign-up form is: the same registration mode, the same gate on a domain that takes no
sign-ups, never on the onion (whose sign-up is the web form's proof-of-work and wait), and only with the image captcha
or none (`offered`)."""
import hashlib
import hmac
import secrets

from flask import current_app, g, render_template

from app.extensions import limiter
import app.api.alpha.routes as alpha_routes   # a module import, as app.shared.account's
from app.branding import current_branding
from app.email import from_header, send_email
from app.onion import is_onion_request
from app.onion_store import request_redis
from app.referral import referral_mode_on
from app.storefront import current_storefront, signup_open_to
from app.utils import captcha_enabled, captcha_kind

CODE_SECONDS = 900               # Pixelfed keeps its code an hour; a quarter of one here
MAX_ATTEMPTS = 5                 # Pixelfed allows 10
MAX_SENDS = 5                    # a day per address: Pixelfed's RESEND_MAX_USES
SEND_LIMIT = '20 per day;3 per 5 minutes'     # per IP: the web form's is 300 a day, 10 in 5 minutes
CHECK_LIMIT = '300 per day;10 per 5 minutes'  # per IP: the web form's
SENDS_SECONDS = 86400


def offered() -> bool:
    """Whether the in-app sign-up is offered here: where the web's form takes sign-ups (an Open or RequireApplication
    site, the domain open to the public), not on the onion, not in referral-code mode (Pixelfed's app sends no code), and
    with no captcha or the image one (the proof-of-work is the web form's own step)."""
    if current_storefront().is_onion or is_onion_request() or referral_mode_on(g.site):
        return False
    mode = g.site.registration_mode
    if mode not in ('Open', 'RequireApplication') or (mode == 'RequireApplication' and not g.site.application_question):
        return False
    if not signup_open_to(current_storefront(), False):
        return False
    return not captcha_enabled() or captcha_kind() == 'image'


def normalised(address) -> str:
    """The address as this module keys it: trimmed and lower case, '' for anything that is no text."""
    return address.strip().lower() if isinstance(address, str) else ''


def _key(address: str, kind: str) -> str:
    """Where one thing about an address is kept, by a digest so that Redis holds no address."""
    return f'signup-{kind}:{hashlib.sha256(address.encode()).hexdigest()}'


def _digest(address: str, code: str) -> str:
    """The HMAC of a code for one address under the app's secret, which is all that is stored of it."""
    return hmac.new(current_app.config['SECRET_KEY'].encode(), f'{address}\n{code}'.encode(), 'sha256').hexdigest()


def send_code(address: str, answer: str | None = None) -> bool:
    """A new code for `address` (any earlier one ends), mailed to it, with the application's answer kept beside it when
    the site asks one. False once the address has had MAX_SENDS today; the per-IP bucket raises the limiter's 429."""
    with limiter.shared_limit(SEND_LIMIT, scope='app-signup-send', exempt_when=alpha_routes.is_trusted_request):
        redis = request_redis()
        sends_key = _key(address, 'sends')
        sends = redis.incr(sends_key)
        if sends == 1:
            redis.expire(sends_key, SENDS_SECONDS)
        if sends > MAX_SENDS:
            return False
        code = f'{secrets.randbelow(10 ** 6):06d}'
        key = _key(address, 'code')
        redis.delete(key)
        redis.hset(key, mapping={'digest': _digest(address, code), 'attempts': 0, 'answer': answer or ''})
        redis.expire(key, CODE_SECONDS)
    name = current_branding().name
    send_email(f'[{name}] Your sign-up code: {code}', sender=from_header(name, current_app.config["MAIL_FROM"]),
               recipients=[address], text_body=render_template('email/signup_code.txt', code=code, site_name=name,
                                                               minutes=CODE_SECONDS // 60),
               html_body=render_template('email/signup_code.html', code=code, site_name=name,
                                         minutes=CODE_SECONDS // 60))
    return True


VALID, INVALID, LOCKED = 'valid', 'invalid', 'locked'


def check_code(address: str, code: str) -> str:
    """VALID, INVALID (wrong, expired or never sent) or LOCKED (MAX_ATTEMPTS used: the code is gone, a new one must be
    sent). Every try counts, the right one too, before it is compared; the comparison is constant-time."""
    with limiter.shared_limit(CHECK_LIMIT, scope='app-signup-check', exempt_when=alpha_routes.is_trusted_request):
        redis = request_redis()
        key = _key(address, 'code')
        stored = redis.hget(key, 'digest')
        if stored is None:
            return INVALID
        if redis.hincrby(key, 'attempts', 1) > MAX_ATTEMPTS:
            redis.delete(key)
            return LOCKED
        stored = stored.decode() if isinstance(stored, bytes) else stored
        return VALID if hmac.compare_digest(stored, _digest(address, code)) else INVALID


def answer_for(address: str) -> str:
    """The application's answer sent with the address's code ('' when none)."""
    answer = request_redis().hget(_key(address, 'code'), 'answer')
    return (answer.decode() if isinstance(answer, bytes) else answer) or ''


def code_used(address: str) -> None:
    """The code is spent: an account was made with it."""
    request_redis().delete(_key(address, 'code'))
