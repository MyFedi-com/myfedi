# This file is part of PieFed, which is licensed under the GNU Affero General Public License (AGPL) version 3.0.
# You should have received a copy of the GPL along with this program. If not, see <http://www.gnu.org/licenses/>.
"""The objects the whole app shares: the database, the caches, Celery, the limiter, the HTTP client. They are made here
and set up in `app.create_app`, which also makes the redis clients.

Modules import them from here, not from `app`: `app/__init__.py` imports every blueprint, so a module that names `app`
is in an import cycle with all of them. This module imports only modules that import nothing of app/ but other such
leaves. `app` still offers these names (`from app import db`); the ones rebound while the app runs are read and written
through to here (`app._AppPackage`).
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
    """The language to show this request in: the account's, else the session's, else the best the browser accepts.
    English when none fits, and outside a request, so mail and CLI output have one too.
    """
    try:
        if current_user.is_authenticated and current_user.interface_language:
            return current_user.interface_language
        elif session.get('ui_language', None):
            return session['ui_language']
        else:
            try:
                return request.accept_languages.best_match(current_app.config['LANGUAGES']) or 'en'
            except:
                return 'en'
    except:
        return 'en'


def get_ip_address() -> str:
    """The client IP address, from the source this deployment is configured to trust; '' outside a request.

    Flask-Limiter's key, IP bans, geolocation and `user.ip_address` are derived from it, so it must never come from
    something the client can write.

    By default it is `request.remote_addr`, which `ProxyFix(x_for=1)` (installed in `create_app`) resolves from the
    entry of `X-Forwarded-For` our one reverse proxy appended. `TRUSTED_CLIENT_IP_HEADER` names a header to read
    instead, for a CDN (Cloudflare: `CF-Connecting-IP`); only set it when infrastructure you control writes that header.
    Of a comma-separated list the last entry is used: every hop appends the address it saw, so only that one cannot be
    forged.

    An onion request (`app.onion.is_onion_request`) gets '': its address is the tor container's, shared by every onion
    visitor, so it must not be banned, geolocated or stored."""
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
    except RuntimeError:
        ip = ''
    return ip


def rate_limit_key() -> str:
    """Flask-Limiter's key function: per client IP, or for an onion request, which has none (see `get_ip_address`), per
    session, account or shared bucket (`app.onion.onion_rate_key`)."""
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


memo_shape = None


def shaped_memo_name(fname: str) -> str:
    """The `make_name` for a memo that pickles app classes: the function's name with the shape of those classes, so a
    release that changes them never reads the old release's memos. `app/__init__.py` sets `memo_shape`.
    """
    return f'{fname}:{memo_shape()}'


compress = Compress()
# Onion buckets go to the RAM-only onion store, the rest to the main Redis (app.onion_store.OnionRoutedStorage).
limiter = Limiter(rate_limit_key)
# Every task acts as the domain that queued it. Named, not imported: that module imports app.storefront, which imports
# this module.
celery = Celery('app', broker=Config.CELERY_BROKER_URL, task_cls='app.celery_acting:ActingTask')

httpx_client = httpx.Client(http2=True, transport=pinned_transport(http2=True))
oauth = OAuth()
redis_client = None
state_redis_client = None
onion_redis_client = None
app_bcrypt = Bcrypt()
