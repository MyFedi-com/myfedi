# This file is part of PieFed, which is licensed under the GNU Affero General Public License (AGPL) version 3.0.
# You should have received a copy of the GPL along with this program. If not, see <http://www.gnu.org/licenses/>.

import functools
import hashlib
import logging
import os
import sys
import types
import warnings
import weakref
from PIL import Image
from flask import json as flask_json, Flask, Request, current_app, g, has_app_context
from app.form_input import refuse_json_that_is_not_an_object  # imports nothing of this package
from flask_smorest import Api
from werkzeug.exceptions import BadRequest
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import cached_property
from celery.signals import task_failure, task_prerun, worker_init, worker_process_init
import sqlalchemy

from config import Config
from app import extensions
from app.constants import IMAGE_PIXEL_CAP
# The shared objects, offered under these names too (see app/extensions.py)
from app.extensions import app_bcrypt, babel, bootstrap, cache, celery, compress, db, get_locale, limiter, login, mail, \
    migrate, oauth, rate_limit_key, shaped_memo_name  # noqa: F401 -- some are only imported from here
from app.cookies import StorefrontSessionInterface, secure_set_cookies
from app.error_counts import ErrorCountHandler, flush_engine
from app.mail_transport import ErrorMailHandler
from app.log_scrub import drop_onion_event, log_onion_safe_exception, scrub as onion_scrub
from app.onion_store import OnionRoutedStorage, RefusedOnionStore, check_onion_store  # noqa: F401 -- registers the onion-routed scheme RATELIMIT_STORAGE_URI names
import sentry_sdk
from app.plugins import load_plugins
from app.preview_cookies import DropPreviewCookies


def _written_through(name: str) -> property:
    """A property of _AppPackage that reads, sets and deletes `name` on app.extensions."""
    return property(lambda package: getattr(extensions, name), lambda package, value: setattr(extensions, name, value),
                    lambda package: delattr(extensions, name))


class _AppPackage(types.ModuleType):
    """This package, with the shared names that get rebound read from and written to app/extensions.py.

    create_app sets the redis clients and tests replace them; a copy here would keep the old one. A class, because a
    module's own `__getattr__` could forward the reads but not the writes."""
    redis_client = _written_through('redis_client')
    state_redis_client = _written_through('state_redis_client')
    onion_redis_client = _written_through('onion_redis_client')
    httpx_client = _written_through('httpx_client')
    get_ip_address = _written_through('get_ip_address')


sys.modules[__name__].__class__ = _AppPackage


# IMAGE_PIXEL_CAP, for every image this process decodes. Pillow checks each size it learns, at Image.open and again for
# GIF frames, ICO entries and TIFF tiles, and raises DecompressionBombError above twice this ceiling, before decoding a
# pixel. Between the ceiling and twice it Pillow only warns, which here means an image within the cap.
Image.MAX_IMAGE_PIXELS = IMAGE_PIXEL_CAP // 2
warnings.filterwarnings('ignore', category=Image.DecompressionBombWarning)

# The shape of what memos pickle (DomainInfo, Branding, a domain's configuration, and Post, PostReply, User, Community
# and CommunityMember rows). Every memo whose value holds one passes `make_name=shaped_memo_name`, whose name carries a
# digest of those classes' fields (`memo_shape`), so new code never reads an entry old code left in redis, or a rollback
# the reverse. Bump MEMO_SHAPE by hand only for a change the fields do not show (a value's meaning).
MEMO_SHAPE = 'v7'


@functools.cache
def memo_shape() -> str:
    """MEMO_SHAPE and a digest of the fields of everything shaped memos pickle. Worked out on first use, as the classes'
    modules are imported at this package's foot."""
    shapes = [('DomainInfo', storefront.DomainInfo._fields), ('Branding', branding.Branding._fields),
              ('domain config', tuple(models.TENANT_COLUMNS))]
    shapes += [(model.__name__, tuple(column.key for column in sqlalchemy.inspect(model).column_attrs))
               for model in (models.Post, models.PostReply, models.User, models.Community, models.CommunityMember)]
    return f'{MEMO_SHAPE}.{hashlib.sha256(repr(shapes).encode()).hexdigest()[:12]}'


extensions.memo_shape = memo_shape


@worker_init.connect
def _close_the_connections_before_the_pool_forks(**kwargs):
    """Building the app in the worker's main process (celery_worker_docker.py) leaves a connection in the pool, whose
    socket the prefork children would share ("lost synchronization with server"). Each child connects for itself."""
    db.session.remove()
    db.engine.dispose()


@worker_process_init.connect
def _forget_the_connections_the_child_inherited(**kwargs):
    """A child re-forked later (--max-tasks-per-child) comes from a main process that may have reconnected since.
    close=False leaves the parent's sockets alone: they are the parent's to close."""
    db.engine.dispose(close=False)


# Held weakly so this list never keeps an app alive.
_engines_to_forget_in_a_child = weakref.WeakSet()


def _forget_inherited_connections():
    """Runs in any forked child (gunicorn's workers under --preload, Celery's prefork pool), which gets a copy of its
    parent's pool: two processes using one connection read each other's answers. close=False leaves the parent's sockets
    alone."""
    for engine in list(_engines_to_forget_in_a_child):
        engine.dispose(close=False)


os.register_at_fork(after_in_child=_forget_inherited_connections)


@task_prerun.connect
def _forget_the_previous_tasks_site(**kwargs):
    """A worker pushes one app context for its whole life (celery_worker_docker.py), so g outlives each task, and a Site
    left in it is detached from its closed session. An eager task runs in its caller's context, whose g.site is live, so
    it is left alone."""
    task = kwargs.get('task')
    if task is not None and task.request.is_eager:
        return
    if has_app_context():
        g.pop('site', None)


class StorefrontApi(Api):
    """The API whose OpenAPI document names the storefront it is read on as "This instance"."""

    def _openapi_json(self):
        """flask-smorest's view for the document, with the request's own storefront as the first server, "This
        instance"."""
        document = self.spec.to_dict()
        # a new list and dict: the spec's own servers are shared by every request
        document['servers'] = [{**document['servers'][0], 'url': storefront_url()}, *document['servers'][1:]]
        return current_app.response_class(flask_json.dumps(document, indent=2, sort_keys=False),
                                          mimetype='application/json')


rest_api = StorefrontApi()


class QueryStringNotUtf8(UnicodeDecodeError, BadRequest):
    """A raw query string that is not UTF-8: a BadRequest, so Flask answers it as a 400, and still the
    UnicodeDecodeError Werkzeug raised, which the API's ApiArgumentsParser.load_querystring catches to answer in its own
    shape."""

    def __init__(self, error: UnicodeDecodeError):
        UnicodeDecodeError.__init__(self, error.encoding, error.object, error.start, error.end, error.reason)
        BadRequest.__init__(self, 'The query string is not UTF-8.')


class PieFedRequest(Request):
    """Flask's Request, except that request.args refuses a query string that is not UTF-8 with a 400. Done where the
    decode happens, not in an errorhandler, so a UnicodeDecodeError raised by application code is still a 500."""

    @cached_property
    def args(self):
        """The query string's arguments; one that is not UTF-8 answers 400 instead of a 500."""
        try:
            return super().args
        except UnicodeDecodeError as error:
            raise QueryStringNotUtf8(error) from error


class StripCookieVaryForAnonymous:
    """WSGI middleware that removes 'Cookie' from the Vary header for requests
    that have no session cookie. This allows Cloudflare to cache responses for
    anonymous users, which Flask's session middleware prevents by always adding
    Vary: Cookie when it processes the session."""

    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        has_session_cookie = 'session=' in environ.get('HTTP_COOKIE', '')

        def custom_start_response(status, headers, exc_info=None):
            if not has_session_cookie:
                new_headers = []
                for name, value in headers:
                    if name.lower() == 'vary':
                        value = ', '.join(
                            part.strip() for part in value.split(',')
                            if part.strip().lower() != 'cookie'
                        )
                    new_headers.append((name, value))
                headers = new_headers
            return start_response(status, headers, exc_info)

        return self.app(environ, custom_start_response)


def create_app(config_class=Config):
    app = Flask(__name__)
    app.request_class = PieFedRequest
    refuse_json_that_is_not_an_object()
    app.config.from_object(config_class)
    if app.config['HTTP_PROTOCOL'] == 'mixed':  # mixed mode is for instances like retro.piefed.com which has a web ui that uses http while federation happens over https
        app.config["SERVER_URL"] = f"https://{app.config['SERVER_NAME']}"
    else:
        app.config["SERVER_URL"] = f"{app.config['HTTP_PROTOCOL']}://{app.config['SERVER_NAME']}"

    if app.config['SENTRY_DSN']:
        sentry_sdk.init(
            dsn=app.config["SENTRY_DSN"],
            enable_tracing=False,
            before_send=drop_onion_event,
        )

    app.session_interface = StorefrontSessionInterface()
    app.after_request(secure_set_cookies)
    app.wsgi_app = StripCookieVaryForAnonymous(ProxyFix(app.wsgi_app, x_for=1))
    app.wsgi_app = DropPreviewCookies(app.wsgi_app)

    app.config["API_TITLE"] = "PieFed 1.8 Alpha API"
    app.config["API_VERSION"] = "alpha 1.8"
    app.config["OPENAPI_VERSION"] = "3.1.1"
    if not app.config["SECRET_KEY"]:
        raise Exception('You must set SECRET_KEY to a random sequence of numbers and letters.')
    if app.config["SERVE_API_DOCS"]:
        app.config["OPENAPI_URL_PREFIX"] = "/api/alpha"
        app.config["OPENAPI_JSON_PATH"] = "/swagger.json"
        app.config["OPENAPI_SWAGGER_UI_PATH"] = "/swagger"
        app.config["OPENAPI_SWAGGER_UI_URL"] = "https://cdn.jsdelivr.net/npm/swagger-ui-dist/"
        app.config["API_SPEC_OPTIONS"] = {
            "security": [{"bearerAuth": []}],
            "components": {
                "securitySchemes": {
                    "bearerAuth": {
                        "type": "http",
                        "scheme": "bearer",
                        "bearerFormat": "JWT",
                    }
                }
            },
            "servers": [
                {
                    "url": "/",  # a placeholder: StorefrontApi serves the request's own storefront here
                    "description": "This instance",
                },
                {
                    "url": "https://piefed.social",
                    "description": "Flagship instance, stable branch",
                },
                {
                    "url": "https://crust.piefed.social",
                    "description": "Official development instance",
                },
            ],
            "info": {
                "title": "PieFed Alpha API",
                "contact": {
                    "name": "Developer",
                    "url": "https://codeberg.org/rimu/pyfedi",
                },
                "license": {
                    "name": "AGPLv3",
                    "url": "https://www.gnu.org/licenses/agpl-3.0.en.html#license-text",
                },
            },
        }
    rest_api.init_app(app)
    rest_api.DEFAULT_ERROR_RESPONSE_NAME = None  # Don't include default errors, define them ourselves

    db.init_app(app)
    with app.app_context():
        _engines_to_forget_in_a_child.update(db.engines.values())
    migrate.init_app(app, db, render_as_batch=True)
    login.init_app(app)
    mail.init_app(app)
    bootstrap.init_app(app)
    babel.init_app(app, locale_selector=get_locale)
    cache.init_app(app)
    compress.init_app(app)
    onion_store_ok = check_onion_store(app)
    # the onion's buckets in memory, as when its store is down; a copy: the class's is shared
    if not onion_store_ok:
        app.config['RATELIMIT_STORAGE_OPTIONS'] = {**app.config['RATELIMIT_STORAGE_OPTIONS'], 'onion': 'memory://'}
    limiter.init_app(app)
    app_bcrypt.init_app(app)
    celery.conf.update(app.config)

    celery.conf.update(CELERY_ROUTES={
        'app.shared.tasks.users.check_user_application': {'queue': 'background'},
        'app.user.utils.purge_user_then_delete_task': {'queue': 'background'},
        'app.payments.tasks.cancel_at_provider_task': {'queue': 'background'},
        'app.community.util.retrieve_mods_and_backfill': {'queue': 'background'},
        'app.discovery.backfill.backfill_discovered_community': {'queue': 'background'},
        'app.discovery.sync.*': {'queue': 'background'},
        'app.community.util.send_to_remote_instance_task': {'queue': 'send'},
        'app.activitypub.signature.post_request': {'queue': 'send'},
        # Maintenance tasks - all go to background queue
        'app.shared.tasks.maintenance.*': {'queue': 'background'},
        'app.merged_page.count_merged_page': {'queue': 'background'},
        'app.admin.routes.*': {'queue': 'background'},
        'app.admin.util.*': {'queue': 'background'},
        'app.shared.tasks.media.*': {'queue': 'background'},
        'app.onion_media_fill.fill_task': {'queue': 'onion_media'},  # never behind backfills
        'app.video_copy_fill.copy_task': {'queue': 'video_copies'},  # their own worker, never background's slots
        'app.video_copy.forget_task': {'queue': 'video_copies'},  # where the copies are mounted
    })

    # Initialize redis_client
    from app.utils import get_redis_connection, get_notable_accounts  # cycle: app.utils needs app.models, imported at the foot of this module
    extensions.redis_client = get_redis_connection(app.config['CACHE_REDIS_URL'])
    extensions.state_redis_client = get_redis_connection(app.config['STATE_REDIS_URL'])
    extensions.onion_redis_client = get_redis_connection(app.config['ONION_REDIS_URL'],
                                                         socket_connect_timeout=app.config['ONION_REDIS_TIMEOUT'],
                                                         socket_timeout=app.config['ONION_REDIS_TIMEOUT']) \
        if onion_store_ok else RefusedOnionStore()

    app.notable = get_notable_accounts()

    oauth.init_app(app)
    if app.config['GOOGLE_OAUTH_CLIENT_ID']:
        oauth.register(
            name='google',
            client_id=app.config['GOOGLE_OAUTH_CLIENT_ID'],
            client_secret=app.config['GOOGLE_OAUTH_SECRET'],
            access_token_url='https://oauth2.googleapis.com/token',
            authorize_url='https://accounts.google.com/o/oauth2/v2/auth',
            api_base_url='https://www.googleapis.com/',
            client_kwargs={'scope': 'email profile'}
        )
    if app.config["MASTODON_OAUTH_CLIENT_ID"]:
        oauth.register(
            name="mastodon",
            client_id=app.config["MASTODON_OAUTH_CLIENT_ID"],
            client_secret=app.config["MASTODON_OAUTH_SECRET"],
            access_token_url=f"https://{app.config['MASTODON_OAUTH_DOMAIN']}/oauth/token",
            authorize_url=f"https://{app.config['MASTODON_OAUTH_DOMAIN']}/oauth/authorize",
            api_base_url=f"https://{app.config['MASTODON_OAUTH_DOMAIN']}/api/v1/",
            client_kwargs={"response_type": "code"}
        )

    if app.config["DISCORD_OAUTH_CLIENT_ID"]:
        oauth.register(
            name="discord",
            client_id=app.config["DISCORD_OAUTH_CLIENT_ID"],
            client_secret=app.config["DISCORD_OAUTH_SECRET"],
            access_token_url="https://discord.com/api/oauth2/token",
            authorize_url="https://discord.com/api/oauth2/authorize",
            api_base_url="https://discord.com/api/",
            client_kwargs={"scope": "identify email"}
        )

    from app.main import bp as main_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(main_bp)

    from app.errors import bp as errors_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(errors_bp)

    from app.admin import bp as admin_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(admin_bp, url_prefix='/admin')

    from app.activitypub import bp as activitypub_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(activitypub_bp)

    from app.auth import bp as auth_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(auth_bp, url_prefix='/auth')

    from app.community import bp as community_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(community_bp, url_prefix='/community')

    from app.post import bp as post_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(post_bp)

    from app.payments import bp as payments_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(payments_bp)

    from app.oauth_server import bp as oauth_server_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(oauth_server_bp)

    from app.mastodon.api import bp as mastodon_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(mastodon_bp)

    from app.peertube.api import bp as peertube_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(peertube_bp)

    from app.lemmy.api import bp as lemmy_bp, v4_bp as lemmy_v4_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(lemmy_bp)
    app.register_blueprint(lemmy_v4_bp)

    from app.gpodder.api import bp as gpodder_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(gpodder_bp)

    from app.user import bp as user_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(user_bp)

    from app.domain import bp as domain_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(domain_bp)

    from app.feed import bp as feed_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(feed_bp)

    from app.blocklist import bp as blocklist_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(blocklist_bp)

    from app.instance import bp as instance_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(instance_bp)

    from app.topic import bp as topic_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(topic_bp)

    from app.chat import bp as chat_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(chat_bp)

    from app.search import bp as search_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(search_bp)

    from app.tag import bp as tag_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(tag_bp)

    from app.dev import bp as dev_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(dev_bp)

    app.register_blueprint(onion_media_bp)  # imported at the end of this module
    app.register_blueprint(c2s_video_bp)  # imported at the end of this module
    app.register_blueprint(tls_check_bp)  # imported at the end of this module

    from app.custom_themes_routes import bp as custom_themes_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(custom_themes_bp)

    app.register_blueprint(tokens_bp)  # imported at the end of this module
    app.register_blueprint(ui_bp)

    from app.api.alpha import bp as app_api_bp  # cycle: the blueprints need app.models, imported at the foot of this module
    app.register_blueprint(app_api_bp)

    # API Namespaces
    # cycle: the blueprints need app.models, imported at the foot of this module
    from app.api.alpha import site_bp, misc_bp, comm_bp, feed_bp, topic_bp, user_bp, \
                              reply_bp, post_bp, upload_bp, private_message_bp, admin_bp, blocklist_bp
    rest_api.register_blueprint(site_bp)
    rest_api.register_blueprint(misc_bp)
    rest_api.register_blueprint(comm_bp)
    rest_api.register_blueprint(feed_bp)
    rest_api.register_blueprint(blocklist_bp)
    rest_api.register_blueprint(topic_bp)
    rest_api.register_blueprint(user_bp)
    rest_api.register_blueprint(reply_bp)
    rest_api.register_blueprint(post_bp)
    rest_api.register_blueprint(upload_bp)
    rest_api.register_blueprint(private_message_bp)
    rest_api.register_blueprint(admin_bp)

    # send error reports via email
    if app.config['MAIL_SERVER'] and app.config['ERRORS_TO']:
        auth = None
        if app.config['MAIL_USERNAME'] or app.config['MAIL_PASSWORD']:
            auth = (app.config['MAIL_USERNAME'],
                    app.config['MAIL_PASSWORD'])
        mail_handler = ErrorMailHandler(
            mailhost=(app.config['MAIL_SERVER'], app.config['MAIL_PORT']),
            fromaddr=(app.config['MAIL_FROM']),
            # a comma-separated list, split, or SMTPHandler sends to one malformed address
            toaddrs=[addr.strip() for addr in app.config['ERRORS_TO'].split(',') if addr.strip()],
            subject='PieFed error',
            credentials=auth, use_tls=app.config['MAIL_USE_TLS'], timeout=5.0,
            interval=app.config['ERROR_MAIL_INTERVAL'])
        mail_handler.setLevel(logging.ERROR)
        mail_handler.addFilter(onion_scrub)
        app.logger.addHandler(mail_handler)

    # No log file: stderr is the only log. An onion request's record is scrubbed by a filter, which the handlers carry
    # too because loggers below `app` skip app.logger's.
    app.logger.addFilter(onion_scrub)
    for handler in app.logger.handlers:
        handler.addFilter(onion_scrub)
    log_onion_safe_exception(app)
    app.logger.setLevel(logging.INFO)

    # One handler only: create_app can run more than once.
    for old in [h for h in app.logger.handlers if isinstance(h, ErrorCountHandler)]:
        app.logger.removeHandler(old)
        old.close()
    task_failure.disconnect(dispatch_uid='error_counts')
    if app.config['ERROR_COUNTS']:
        error_counts = ErrorCountHandler(flush_engine(app.config['SQLALCHEMY_DATABASE_URI']))
        app.logger.addHandler(error_counts)
        task_failure.connect(error_counts.task_failed, weak=False, dispatch_uid='error_counts')  # Celery logs elsewhere

    # Load plugins
    load_plugins()

    from app.request_hooks import register_request_hooks  # cycle: app.request_hooks imports app.models, which imports db from this package
    # After compress.init_app(app): Flask runs after_request callbacks in reverse registration order, so ours runs first
    # and Flask-Compress then appends Accept-Encoding to the Vary header ours merged. Pinned by test_request_hooks.py's
    # test_after_request_runs_before_flask_compress.
    register_request_hooks(app)

    return app


from app import models
from app.storefront import storefront_url
from app import branding, storefront  # down here, as above: memo_shape reads their classes' fields
from app.onion_media_routes import bp as onion_media_bp  # down here: it imports db and celery from this package
from app.video_copy_routes import bp as c2s_video_bp  # down here, as onion_media_bp
from app.tls_check import bp as tls_check_bp  # down here, as onion_media_bp
from app.tokens.routes import bp as tokens_bp  # down here: it imports db from this package
from app.ui_routes import bp as ui_bp  # down here, as above
from app.shared.tasks import adds, blocks, deletes, flags, follows, groups, likes, locks, media, notes, pages, \
    people, removes, users  # noqa: F401 -- registers their tasks: task_selector finds them by name
from app.atproto import ingest  # noqa: F401 -- likewise: app.atproto.actors queues its backfill_task by name
