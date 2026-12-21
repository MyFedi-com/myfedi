# This file is part of PieFed, which is licensed under the GNU Affero General Public License (AGPL) version 3.0.
# You should have received a copy of the GPL along with this program. If not, see <http://www.gnu.org/licenses/>.
"""The objects the whole app shares: the database, the caches, Celery, the limiter, the redis clients.

They are made here and set up in `app.create_app`. Modules import them from here, not from `app`: `app/__init__.py`
imports every blueprint, so a module that names `app` is in an import cycle with all of them. This module may import only
modules that import nothing of app/ but other such leaves (tests/test_import_cycles.py).

`app` still offers all of these names (`from app import db`). The ones that are rebound while the app runs, or by a
test, are read and written through to here (`app._AppPackage`), so there is one value whichever name is used.
"""
from celery import Celery
from flask import current_app, request, session
from flask_babel import Babel, lazy_gettext as _l
from flask_bcrypt import Bcrypt
from flask_bootstrap import Bootstrap5
from flask_caching import Cache
from flask_compress import Compress
from flask_limiter import Limiter
from flask_login import current_user
from flask_mail import Mail
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy_searchable import make_searchable
import httpx
from authlib.integrations.flask_client import OAuth

from config import Config
from app.cookies import StorefrontLoginManager
from app.onion import is_onion_request, onion_rate_key
from app.pinned_http import pinned_transport


def get_locale():
    try:
        if current_user.is_authenticated and current_user.interface_language:
            return current_user.interface_language
        elif session.get('ui_language', None):
            return session['ui_language']
        else:
            try:
                # `or 'en'`: best_match returns None -- it does not raise --
                # when the request sends no Accept-Language header at all, or
                # one that matches nothing in LANGUAGES. The bare except below
                # only catches exceptions, so that None was returned to callers
                # as if it were a locale. dateparser.parse(languages=[None])
                # raises, which app/post/forms.py's bare `except Exception`
                # then reported to the user as "Invalid." for every reminder.
                return request.accept_languages.best_match(current_app.config['LANGUAGES']) or 'en'
            except:
                return 'en'
    except:
        return 'en'


def get_ip_address() -> str:
    """The client IP address, from the source this deployment is configured to trust.

    This is Flask-Limiter's key function (see `limiter` below) and, re-exported as
    `app.utils.ip_address`, the value IP bans, the honeypot ban, geolocation and the
    `user.ip_address` audit column are derived from. Everything here therefore has to
    come from a source the client cannot write: a client that can choose this value
    chooses its own rate-limit bucket and steps around an IP ban.

    By default it is `request.remote_addr`, which `ProxyFix(x_for=1)` (installed in
    `create_app`) has already resolved from the last entry of `X-Forwarded-For` - the
    entry appended by the one trusted reverse proxy PieFed sits behind. Caddy and
    nginx operators need to configure nothing.

    `TRUSTED_CLIENT_IP_HEADER` names a header to read instead. That is for the CDN
    case, where a single-IP header is authoritative and `X-Forwarded-For`'s last hop
    is the CDN rather than the client (Cloudflare: `CF-Connecting-IP`). Only set it
    when the named header is written by infrastructure you control.

    If the configured header holds a comma-separated list, the LAST entry is used.
    That is counter-intuitive and deliberate: every hop APPENDS the address it saw,
    so the last entry is the one written by the proxy nearest PieFed - the only entry
    a client cannot forge. The first entry is simply whatever the client sent, which
    is what this function used to return.

    An onion request (`app.onion.is_onion_request`, checked before any header) gets
    `''`: its address is the tor container's, shared by every onion visitor, so it
    identifies nobody and must not be banned, geolocated or stored.
    """
    if is_onion_request():
        return ''
    try:
        header_name = current_app.config.get('TRUSTED_CLIENT_IP_HEADER')
        ip = request.headers.get(header_name) if header_name else None
        if ip and ',' in ip:
            ip = ip[ip.rindex(',') + 1:]
        ip = ip.strip() if ip else ''
        if not ip:
            ip = request.remote_addr or ''
    except RuntimeError:  # no application or request context (e.g. a CLI command)
        ip = ''
    return ip


def rate_limit_key() -> str:
    """Flask-Limiter's key function. An onion request has no address of its own (see `get_ip_address`), so it is
    limited per session once its sid has come back in the session cookie, per account on the alpha API, and in one
    shared `onion-anon` bucket otherwise (`app.onion.onion_rate_key`). Everything else is limited per client IP, as
    before."""
    if is_onion_request():
        return onion_rate_key()
    return get_ip_address()


db = SQLAlchemy(session_options={"autoflush": False}, engine_options={'pool_size': Config.DB_POOL_SIZE, 'max_overflow': Config.DB_MAX_OVERFLOW, 'pool_recycle': 3600, 'pool_pre_ping': True})
make_searchable(db.metadata)
migrate = Migrate()
login = StorefrontLoginManager()
login.login_view = 'auth.login'
login.login_message = _l('Please log in to access this page.')
mail = Mail()
bootstrap = Bootstrap5()
babel = Babel(locale_selector=get_locale)
cache = Cache()


memo_shape = None   # the shape's name: app/__init__.py sets it, as it reads the classes memos pickle


def shaped_memo_name(fname: str) -> str:
    return f'{fname}:{memo_shape()}'


compress = Compress()
# Storage from RATELIMIT_STORAGE_URI and RATELIMIT_STORAGE_OPTIONS (config.py): onion buckets in the RAM-only onion
# store, the rest in the main Redis (app.onion_store.OnionRoutedStorage)
limiter = Limiter(rate_limit_key)
# Every task acts as the domain that queued it (app.celery_acting, plan C3); named, not imported, as that module imports
# app.storefront, which imports this module
celery = Celery('app', broker=Config.CELERY_BROKER_URL, task_cls='app.celery_acting:ActingTask')

httpx_client = httpx.Client(http2=True, transport=pinned_transport(http2=True))  # R162
oauth = OAuth()
redis_client = None  # set in create_app()
state_redis_client = None  # STATE_REDIS_URL (config.py): scraper bans and honeypot hits; set in create_app()
onion_redis_client = None  # the RAM-only onion store (ONION_REDIS_URL, app/onion_store.py); set in create_app()
app_bcrypt = Bcrypt()
