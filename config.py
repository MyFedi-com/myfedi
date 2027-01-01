import importlib.util
import logging
import ipaddress
import os

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

basedir = os.path.abspath(os.path.dirname(__file__))


def _app_version():
    """app.constants.VERSION, read from the file rather than imported: importing app.constants runs app/__init__.py,
    which imports Config from here, so `import config` first in a fresh interpreter would fail. app/constants.py
    imports nothing, so loading it standalone is safe."""
    spec = importlib.util.spec_from_file_location('_piefed_constants',
                                                  os.path.join(basedir, 'app', 'constants.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.VERSION

load_dotenv(os.path.join(basedir, '.env'))


def ip_list(value, default: str = '') -> list:
    """One or more IP addresses from configuration, always as a list of strings.

    Accepts the comma-separated string an environment variable carries and the list a Python config sets. Never compare
    an address against the raw setting: `x in y` is membership over a list but a SUBSTRING test over a string, so
    '2.168.1.1' would match '192.168.1.10' and gain its exemption. Used here to parse the environment and by the caller
    to normalise what it was handed, so the two cannot disagree."""
    if value is None or value == '':
        value = default
    if isinstance(value, str):
        value = value.split(',')
    return [str(entry).strip() for entry in value if str(entry).strip()]

def safe_int_env(var_name: str, default: int = 0) -> int:
    raw = os.getenv(var_name, default)
    try:
        return int(raw)
    except(ValueError, TypeError):
        logger.warning(f"env {var_name}={raw} is not a valid int. Setting default: {default}")
        return default


def limits_redis_uri(url: str) -> str:
    """A Redis URL as the limits library reads it, for RATELIMIT_STORAGE_OPTIONS: a unix socket is `redis+unix://`."""
    return 'redis+' + url if url.startswith('unix://') else url


class Config(object):
    SERVER_NAME = os.environ.get('SERVER_NAME').lower() or 'localhost'
    SECRET_KEY = os.environ.get('SECRET_KEY')
    JWT_EXPIRY_DAYS = int(os.environ.get('JWT_EXPIRY_DAYS') or 365)
    SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL') or \
                              'sqlite:///' + os.path.join(basedir, 'app.db')
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    MAIL_SERVER = os.environ.get('MAIL_SERVER') or None
    MAIL_PORT = int(os.environ.get('MAIL_PORT') or 25)
    # True = STARTTLS on a plain connection; False (unset, or a false word) = implicit TLS (SMTP_SSL)
    MAIL_USE_TLS = (os.environ.get('MAIL_USE_TLS') or '').strip().lower() not in ('', '0', 'false', 'no', 'off')
    MAIL_USERNAME = os.environ.get('MAIL_USERNAME') or None
    MAIL_PASSWORD = os.environ.get('MAIL_PASSWORD') or None
    MAIL_TIMEOUT = float(os.environ.get('MAIL_TIMEOUT') or 30)   # seconds a silent mail server may hold a Celery worker
    MAIL_FROM = os.environ.get('MAIL_FROM') or 'noreply@' + os.environ.get('SERVER_NAME')
    ERRORS_TO = os.environ.get('ERRORS_TO') or ''
    ERROR_MAIL_INTERVAL = float(os.environ.get('ERROR_MAIL_INTERVAL') or 300)   # seconds between error reports, per process
    ERROR_COUNTS = os.environ.get('ERROR_COUNTS', 'True') in ('True', 'true', '1')
    LANGUAGES = ['ca', 'ceb', 'de', 'en', 'es', 'eu', 'fi', 'fil', 'fr', 'hi', 'it', 'ja', 'ko', 'pl', 'ru', 'uk', 'zh']
    FULL_AP_CONTEXT = bool(int(os.environ.get('FULL_AP_CONTEXT', 0)))
    # Refuse an inbound HTTP signature that does not cover (request-target), host,
    # date (and digest on a POST). Off logs the gap instead; switched on only after the logs are reviewed.
    SIG_REQUIRED_HEADERS_ENFORCE = os.environ.get('SIG_REQUIRED_HEADERS_ENFORCE', '0') == '1'
    CACHE_TYPE = os.environ.get('CACHE_TYPE') or 'FileSystemCache'
    CACHE_REDIS_URL = os.environ.get('CACHE_REDIS_URL') or 'redis://localhost:6379/1'
    # The RAM-only onion store (app/onion_store.py): a Redis run with `save ""`, `appendonly no` and no volume. Every key an
    # onion request writes goes here, never to CACHE_REDIS_URL, whose Redis persists to disk.
    ONION_REDIS_URL = os.environ.get('ONION_REDIS_URL') or 'redis://localhost:6379/2'
    # What the site keeps about visitors and must not lose while the cache is full: scraper bans and honeypot hits
    # (app.main.routes.honey_pot) and the rate limiter's counters. CACHE_REDIS_URL by default; point it at a Redis that
    # does not evict when the cache does, or a swarm of addresses can evict the bans and the sign-in limits with it.
    STATE_REDIS_URL = os.environ.get('STATE_REDIS_URL') or CACHE_REDIS_URL
    # Seconds the onion client and the limiter's onion storage wait to connect, and for a reply. The store is a local
    # container that answers in well under a millisecond, so half a second is only ever reached when it is gone: an
    # unreachable host that drops packets (not refusing them) then costs an onion request half a second per call, not
    # a hang.
    ONION_REDIS_TIMEOUT = 0.5
    CACHE_DIR = os.environ.get('CACHE_DIR') or '/dev/shm/pyfedi'
    CACHE_DEFAULT_TIMEOUT = 300
    CACHE_THRESHOLD = 1000
    CACHE_KEY_PREFIX = 'pyfedi'
    COMPRESS_ALGORITHM = 'gzip'  # one variant only - br/zstd as well would fragment nginx's proxy_cache
    COMPRESS_LEVEL = 6
    COMPRESS_MIN_SIZE = 4096
    COMPRESS_STREAMS = False
    CELERY_BROKER_URL = os.environ.get('CELERY_BROKER_URL') or 'redis://localhost:6379/0'
    RESULT_BACKEND = os.environ.get('RESULT_BACKEND') or 'redis://localhost:6379/0'
    SQLALCHEMY_ECHO = False     # set to true to see SQL in console
    WTF_CSRF_TIME_LIMIT = None  # a value of None ensures csrf token is valid for the lifetime of the session
    HTTP_PROTOCOL = os.environ.get('HTTP_PROTOCOL') or 'https'  # useful during development
    # Scheme of a URL built outside a request (Celery, CLI). In a request the storefront's own scheme is used.
    PREFERRED_URL_SCHEME = 'https' if HTTP_PROTOCOL in ('https', 'mixed') else HTTP_PROTOCOL

    # Where the client IP used for rate limiting, IP bans, geolocation and the audit
    # trail comes from. Empty (the default) means request.remote_addr, which
    # ProxyFix(x_for=1) resolves from the last entry of X-Forwarded-For: correct behind
    # one trusted reverse proxy such as Caddy or nginx. Set it to a header name only
    # when a CDN in front of PieFed publishes the real client there and the client
    # cannot supply it themselves (Cloudflare: CF-Connecting-IP). See env.sample.
    TRUSTED_CLIENT_IP_HEADER = os.environ.get('TRUSTED_CLIENT_IP_HEADER') or ''
    # The address of Caddy's internal onion listener on pyfedi.network. A request
    # is onion only when it carries `X-PieFed-Via: onion` AND its TCP peer is this one address. Unset, no request is.
    ONION_PROXY_IP = os.environ.get('ONION_PROXY_IP')
    # The addresses that may ask /tls-check, comma-separated: the web server's, and that of whatever copies the list of
    # names. Unset, nobody may. See docs/hosted-domain-certificates.md.
    TLS_CHECK_CALLERS = os.environ.get('TLS_CHECK_CALLERS') or ''
    # The addresses, IPv4 and IPv6, that every hosted domain must point to, comma-separated. Set, each domain is checked
    # every minute (app/domain_check.py), and a new one may have a certificate only once its DNS is right. An entry that
    # is no address stops the process here: a typo must not make every domain look lost.
    SITE_ADDRESSES = tuple(ipaddress.ip_address(part.strip())
                           for part in (os.environ.get('SITE_ADDRESSES') or '').split(',') if part.strip())
    # Where the check visits the domains, as host:port, when the app cannot reach its host's public address
    SITE_HTTPS_ADDRESS = os.environ.get('SITE_HTTPS_ADDRESS') or ''
    # Who issues this site's certificates, as CAA records name them
    CERTIFICATE_AUTHORITIES = tuple(part.strip().lower() for part in
                                    (os.environ.get('CERTIFICATE_AUTHORITIES') or 'letsencrypt.org').split(',')
                                    if part.strip())

    BOUNCE_ADDRESS = os.environ.get('BOUNCE_ADDRESS') or MAIL_FROM or ''    # Warning: all emails in this inbox will be deleted!
    BOUNCE_HOST = os.environ.get('BOUNCE_HOST') or ''
    BOUNCE_HOST_TYPE = os.environ.get('BOUNCE_HOST_TYPE') or ''     # imap or pop3
    BOUNCE_USERNAME = os.environ.get('BOUNCE_USERNAME') or ''
    BOUNCE_PASSWORD = os.environ.get('BOUNCE_PASSWORD') or ''

    BOOTSTRAP_SERVE_LOCAL = True

    SENTRY_DSN = os.environ.get('SENTRY_DSN') or None

    AWS_REGION = os.environ.get('AWS_REGION') or None

    SESSION_COOKIE_SECURE = os.environ.get('SESSION_COOKIE_SECURE', '1') in ('1', 'true', 'True')
    SESSION_COOKIE_HTTPONLY = os.environ.get('SESSION_COOKIE_HTTPONLY', '1') in ('1', 'true', 'True')
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE   # per storefront at request time: app.cookies
    SESSION_COOKIE_SAMESITE = 'Lax'

    CLOUDFLARE_API_TOKEN = os.environ.get('CLOUDFLARE_API_TOKEN') or ''
    CLOUDFLARE_ZONE_ID = os.environ.get('CLOUDFLARE_ZONE_ID') or ''

    SPICY_UNDER_10 = float(os.environ.get('SPICY_UNDER_10', 1.0))
    SPICY_UNDER_30 = float(os.environ.get('SPICY_UNDER_30', 1.0))
    SPICY_UNDER_60 = float(os.environ.get('SPICY_UNDER_60', 1.0))

    IPINFO_TOKEN = os.environ.get('IPINFO_TOKEN') or ''

    NUM_CPU = int(os.environ.get('NUM_CPU') or 0)
    # How many peers refresh_instance_chooser asks at once
    INSTANCE_CHOOSER_FETCHES = max(1, int(os.environ.get('INSTANCE_CHOOSER_FETCHES') or 4))
    # Loops drops a first Follow: seconds until it is sent again
    LOOPS_FOLLOW_RESEND_SECONDS = int(os.environ.get('LOOPS_FOLLOW_RESEND_SECONDS') or 300)

    DB_POOL_SIZE = os.environ.get('DB_POOL_SIZE') or 10
    DB_MAX_OVERFLOW = os.environ.get('DB_MAX_OVERFLOW') or 30

    LOG_ACTIVITYPUB_TO_DB = os.environ.get('LOG_ACTIVITYPUB_TO_DB') or False
    LOG_ACTIVITYPUB_TO_FILE = os.environ.get('LOG_ACTIVITYPUB_TO_FILE') or False

    PAYMENT_SECRETS_KEY = os.environ.get('PAYMENT_SECRETS_KEY') or ''

    # Fernet keys, newest first, comma separated: members' tokens for connected accounts are sealed under them
    CONNECTIONS_SECRETS_KEY = os.environ.get('CONNECTIONS_SECRETS_KEY') or ''
    BLUESKY_OAUTH_KEY = os.environ.get('BLUESKY_OAUTH_KEY') or ''
    # where Bluesky identities resolve: did:plc documents, handles DNS alone names, and the sign-in for no handle
    BLUESKY_PLC_URL = os.environ.get('BLUESKY_PLC_URL') or 'https://plc.directory'
    BLUESKY_RESOLVER = os.environ.get('BLUESKY_RESOLVER') or 'https://bsky.social'
    BLUESKY_DEFAULT_SERVER = os.environ.get('BLUESKY_DEFAULT_SERVER') or 'https://bsky.social'
    # Bluesky accounts PieFed hosts on its own PDS: its address
    # and admin password; how many may be active at once, and how many the PDS may hold (the relay's account limit);
    # how slots are kept (sticky | ranked); and the PDS-wide write budget a second, an hour and a day
    ATPROTO_PDS_URL = (os.environ.get('ATPROTO_PDS_URL') or '').rstrip('/')
    ATPROTO_PDS_ADMIN_PASSWORD = os.environ.get('ATPROTO_PDS_ADMIN_PASSWORD') or ''
    ATPROTO_MAX_ACCOUNTS = int(os.environ.get('ATPROTO_MAX_ACCOUNTS') or 100)
    ATPROTO_HOSTED_LIMIT = int(os.environ.get('ATPROTO_HOSTED_LIMIT') or 100)
    ATPROTO_SLOT_POLICY = os.environ.get('ATPROTO_SLOT_POLICY') or 'sticky'
    # first labels no member's handle may have: hosts the site's domains already serve something else on
    ATPROTO_RESERVED_LABELS = os.environ.get('ATPROTO_RESERVED_LABELS') or \
        'www,mail,smtp,imap,pop,ftp,pds,api,admin,pay,mta-sts,autoconfig,autodiscover'
    ATPROTO_BUDGET_SECOND = int(os.environ.get('ATPROTO_BUDGET_SECOND') or 40)
    ATPROTO_BUDGET_HOUR = int(os.environ.get('ATPROTO_BUDGET_HOUR') or 2000)
    ATPROTO_BUDGET_DAY = int(os.environ.get('ATPROTO_BUDGET_DAY') or 18000)
    # the Jetstream (v2) `flask atproto-jetstream` follows for the ATProto accounts members follow
    ATPROTO_JETSTREAM_URL = os.environ.get('ATPROTO_JETSTREAM_URL') or \
        'wss://jetstream.us-east.bsky.network/xrpc/network.bsky.jetstream.subscribeEvents'
    ATPROTO_JETSTREAM_RECHECK = int(os.environ.get('ATPROTO_JETSTREAM_RECHECK') or 60)   # seconds between looks at follows
    FACEBOOK_APP_ID = os.environ.get('FACEBOOK_APP_ID') or ''
    FACEBOOK_APP_SECRET = os.environ.get('FACEBOOK_APP_SECRET') or ''
    FACEBOOK_GRAPH_VERSION = os.environ.get('FACEBOOK_GRAPH_VERSION') or 'v27.0'
    INSTAGRAM_APP_ID = os.environ.get('INSTAGRAM_APP_ID') or ''
    INSTAGRAM_APP_SECRET = os.environ.get('INSTAGRAM_APP_SECRET') or ''
    YOUTUBE_OAUTH_CLIENT_ID = os.environ.get('YOUTUBE_OAUTH_CLIENT_ID') or ''
    YOUTUBE_OAUTH_SECRET = os.environ.get('YOUTUBE_OAUTH_SECRET') or ''
    YOUTUBE_DAILY_UPLOADS = int(os.environ.get('YOUTUBE_DAILY_UPLOADS') or 100)   # the Google project's videos.insert quota
    STRIPE_SECRET_KEY = os.environ.get('STRIPE_SECRET_KEY') or ''
    STRIPE_PUBLISHABLE_KEY = os.environ.get('STRIPE_PUBLISHABLE_KEY') or ''
    STRIPE_MONTHLY_SMALL = os.environ.get('STRIPE_MONTHLY_SMALL') or ''
    STRIPE_MONTHLY_BIG = os.environ.get('STRIPE_MONTHLY_BIG') or ''
    STRIPE_MONTHLY_SMALL_TEXT = os.environ.get('STRIPE_MONTHLY_SMALL_TEXT') or ''
    STRIPE_MONTHLY_BIG_TEXT = os.environ.get('STRIPE_MONTHLY_BIG_TEXT') or ''
    WEBHOOK_SIGNING_SECRET = os.environ.get('WEBHOOK_SIGNING_SECRET') or ''
    WEBHOOK_SECRET = os.environ.get('WEBHOOK_SECRET') or ''

    S3_REGION = os.environ.get('S3_REGION') or ''
    S3_ENDPOINT = os.environ.get('S3_ENDPOINT') or ''
    S3_BUCKET = os.environ.get('S3_BUCKET') or ''
    S3_ACCESS_KEY = os.environ.get('S3_ACCESS_KEY') or ''
    S3_ACCESS_SECRET = os.environ.get('S3_ACCESS_SECRET') or ''
    S3_PUBLIC_URL = os.environ.get('S3_PUBLIC_URL') or ''
    S3_PUBLIC_ACL = os.environ.get('S3_PUBLIC_ACL') or False
    S3_STORAGE_CLASS = os.environ.get('S3_STORAGE_CLASS') or ''

    GOOGLE_OAUTH_CLIENT_ID = os.environ.get('GOOGLE_OAUTH_CLIENT_ID') or ''
    GOOGLE_OAUTH_SECRET = os.environ.get('GOOGLE_OAUTH_SECRET') or ''

    MASTODON_OAUTH_CLIENT_ID = os.environ.get('MASTODON_OAUTH_CLIENT_ID') or ""
    MASTODON_OAUTH_SECRET = os.environ.get("MASTODON_OAUTH_SECRET") or ""
    MASTODON_OAUTH_DOMAIN = os.environ.get("MASTODON_OAUTH_DOMAIN") or ""

    DISCORD_OAUTH_CLIENT_ID = os.environ.get('DISCORD_OAUTH_CLIENT_ID') or ""
    DISCORD_OAUTH_SECRET = os.environ.get('DISCORD_OAUTH_SECRET') or ""

    # The domains each social login is offered on, comma-separated (`a.example,b.example`): those whose redirect URIs
    # the provider's app lists. Empty: every domain.
    GOOGLE_OAUTH_FOR_DOMAINS = os.environ.get('GOOGLE_OAUTH_FOR_DOMAINS') or ''
    MASTODON_OAUTH_FOR_DOMAINS = os.environ.get('MASTODON_OAUTH_FOR_DOMAINS') or ''
    DISCORD_OAUTH_FOR_DOMAINS = os.environ.get('DISCORD_OAUTH_FOR_DOMAINS') or ''

    # enable the aplha api
    ENABLE_ALPHA_API = os.environ.get('ENABLE_ALPHA_API') or False
    # Always a list (see ip_list): these addresses skip the limits on password guessing at /api/alpha/user/login and
    # /api/alpha/user/verify_credentials.
    SKIP_RATE_LIMIT_IPS = ip_list(os.environ.get('SKIP_RATE_LIMIT_IPS'), '127.0.0.1')
    SERVE_API_DOCS = os.environ.get('SERVE_API_DOCS') or False
    RATELIMIT_ENABLED = os.environ.get('RATELIMIT_ENABLED', 'True') in ('True', 'true', '1')
    # Flask-Limiter's storage (app.onion_store.OnionRoutedStorage): an onion request's buckets in the onion store, the
    # rest in STATE_REDIS_URL. A unix socket URL is `redis+unix://` to the limits library.
    RATELIMIT_STORAGE_URI = 'onion-routed://'
    RATELIMIT_STORAGE_OPTIONS = {'main': limits_redis_uri(STATE_REDIS_URL), 'onion': limits_redis_uri(ONION_REDIS_URL),
                                 'onion_options': {'socket_connect_timeout': ONION_REDIS_TIMEOUT,
                                                   'socket_timeout': ONION_REDIS_TIMEOUT}}

    # Plugins
    ENABLE_WEBHOOK_ROUTE = os.environ.get('ENABLE_WEBHOOK_ROUTE', False) in ("True", "true", "1")

    IMAGE_HASHING_ENDPOINT = os.environ.get('IMAGE_HASHING_ENDPOINT') or ''

    FLAG_THROWAWAY_EMAILS = os.environ.get('FLAG_THROWAWAY_EMAILS') or False

    NOTIF_SERVER = os.environ.get('NOTIF_SERVER') or ''

    # Mastodon streaming: empty is off. Otherwise the base URL apps
    # connect to, e.g. 'wss://piefed.example'; '{domain}' in it is each domain's own name ('wss://{domain}'). The
    # process (entrypoint_streaming.sh) and the proxy's /api/v1/streaming route must be there before it is set.
    STREAMING_URL = os.environ.get('STREAMING_URL') or ''
    STREAMING_THREADS = int(os.environ.get('STREAMING_THREADS') or 4)
    STREAMING_MAX_PER_USER = int(os.environ.get('STREAMING_MAX_PER_USER') or 8)
    STREAMING_MAX_PER_IP = int(os.environ.get('STREAMING_MAX_PER_IP') or 16)
    # The peers whose X-Forwarded-For (or TRUSTED_CLIENT_IP_HEADER) the streaming process believes: the reverse proxy
    # in front of it. Addresses or CIDR ranges, comma separated; loopback only by default.
    STREAMING_TRUSTED_PROXIES = os.environ.get('STREAMING_TRUSTED_PROXIES') or '127.0.0.1,::1'
    STREAMING_MAX_CONNECTIONS = int(os.environ.get('STREAMING_MAX_CONNECTIONS') or 2000)
    STREAMING_QUEUE = int(os.environ.get('STREAMING_QUEUE') or 100)
    STREAMING_BACKLOG = int(os.environ.get('STREAMING_BACKLOG') or 1000)
    STREAMING_IDLE_SECONDS = int(os.environ.get('STREAMING_IDLE_SECONDS') or 300)

    # CORS configuration
    CORS_ALLOW_ORIGIN = os.environ.get('CORS_ALLOW_ORIGIN') or '*'

    PAGE_LENGTH = int(os.environ.get('PAGE_LENGTH') or 100)

    # Largest request body accepted, in bytes; anything bigger is refused with 413 before it is read
    MAX_CONTENT_LENGTH = int(os.environ.get('MAX_CONTENT_LENGTH') or 100 * 1024 * 1024)

    CUSTOM_THEME_MAX_FILE_BYTES = int(os.environ.get('CUSTOM_THEME_MAX_FILE_BYTES') or 2 * 1024 * 1024)
    CUSTOM_THEME_MAX_BYTES = int(os.environ.get('CUSTOM_THEME_MAX_BYTES') or 10 * 1024 * 1024)
    CUSTOM_THEME_MAX_FILES = int(os.environ.get('CUSTOM_THEME_MAX_FILES') or 50)
    CUSTOM_THEME_MAX_CSS_BYTES = int(os.environ.get('CUSTOM_THEME_MAX_CSS_BYTES') or 512 * 1024)
    CUSTOM_THEME_MAX_TEMPLATES = int(os.environ.get('CUSTOM_THEME_MAX_TEMPLATES') or 100)
    CUSTOM_THEME_MAX_TEMPLATE_BYTES = int(os.environ.get('CUSTOM_THEME_MAX_TEMPLATE_BYTES') or 256 * 1024)
    CUSTOM_THEME_MAX_SCRIPT_BYTES = int(os.environ.get('CUSTOM_THEME_MAX_SCRIPT_BYTES') or 512 * 1024)
    CUSTOM_THEME_MAX_ARCHIVE_BYTES = int(os.environ.get('CUSTOM_THEME_MAX_ARCHIVE_BYTES') or 12 * 1024 * 1024)

    # Where the onion remote-media proxy caches fetched files; never inside media/
    MEDIA_PROXY_DIR = os.environ.get('MEDIA_PROXY_DIR') or os.path.join(basedir, 'media_proxy')
    # Free bytes a fill leaves on the cache's disk; unset means 20 GiB (DISK_RESERVE in app/onion_media_fill.py),
    # for a cache that shares its disk with Postgres. A cache on a volume of its own can set much less.
    MEDIA_PROXY_DISK_RESERVE = int(os.environ['MEDIA_PROXY_DISK_RESERVE']) \
        if os.environ.get('MEDIA_PROXY_DISK_RESERVE') else None

    # Copies of other servers' videos, played through the C2S API. Unset
    # VIDEO_COPY_DIR turns the feature off; the directory is never created by the app, and the web server serves it.
    VIDEO_COPY_DIR = os.environ.get('VIDEO_COPY_DIR') or None
    VIDEO_COPY_MAX_SIDE = int(os.environ.get('VIDEO_COPY_MAX_SIDE') or 480)                  # a copy's short side, px
    VIDEO_COPY_MAX_BYTES = int(os.environ.get('VIDEO_COPY_MAX_BYTES') or 500 * 1000 * 1000)  # a fetch and a copy
    VIDEO_COPY_KEEP_DAYS = int(os.environ.get('VIDEO_COPY_KEEP_DAYS') or 7)                  # after the last play
    VIDEO_COPY_CAP_BYTES = int(os.environ.get('VIDEO_COPY_CAP_BYTES') or 20 * 1000 ** 3)     # all copies
    VIDEO_COPY_AT_ONCE = int(os.environ.get('VIDEO_COPY_AT_ONCE') or 2)                      # copies made at once
    VIDEO_COPY_ADDRESS_SECONDS = int(os.environ.get('VIDEO_COPY_ADDRESS_SECONDS') or 86400)  # a play address lives

    # Image formats
    MEDIA_IMAGE_MAX_DIMENSION = int(os.environ.get('MEDIA_IMAGE_MAX_DIMENSION') or 2000)

    MEDIA_IMAGE_FORMAT = os.environ.get('MEDIA_IMAGE_FORMAT') or ''
    MEDIA_IMAGE_QUALITY = int(os.environ.get('MEDIA_IMAGE_QUALITY') or 90)

    MEDIA_IMAGE_MEDIUM_FORMAT = os.environ.get('MEDIA_IMAGE_MEDIUM_FORMAT') or 'WEBP'
    MEDIA_IMAGE_MEDIUM_QUALITY = int(os.environ.get('MEDIA_IMAGE_MEDIUM_QUALITY') or 93)

    MEDIA_IMAGE_THUMBNAIL_FORMAT = os.environ.get('MEDIA_IMAGE_THUMBNAIL_FORMAT') or 'WEBP'
    MEDIA_IMAGE_THUMBNAIL_QUALITY = int(os.environ.get('MEDIA_IMAGE_THUMBNAIL_QUALITY') or 93)

    FILE_UPLOAD_QUOTA = int(os.environ.get('FILE_UPLOAD_QUOTA') or 52428800)   # default 50 MB

    # LDAP configuration - common config
    LDAP_SERVER = os.environ.get('LDAP_SERVER') or ''
    LDAP_PORT = int(os.environ.get('LDAP_PORT') or 389)
    LDAP_USE_SSL = os.environ.get('LDAP_USE_SSL', '0') in ('1', 'true', 'True')
    LDAP_USE_TLS = os.environ.get('LDAP_USE_TLS', '0') in ('1', 'true', 'True')
    LDAP_BASE_DN = os.environ.get('LDAP_BASE_DN') or ''

    # LDAP configuration - used to write to, so other services can use their instance credentials to log in
    LDAP_WRITE_ENABLE = os.environ.get('LDAP_WRITE_ENABLE', '0') in ('1', 'true', 'True')
    LDAP_WRITE_BIND_DN = os.environ.get('LDAP_WRITE_BIND_DN') or ''
    LDAP_WRITE_BIND_PASSWORD = os.environ.get('LDAP_WRITE_BIND_PASSWORD') or ''
    LDAP_WRITE_USER_FILTER = os.environ.get('LDAP_WRITE_USER_FILTER') or '(uid={username})'
    LDAP_WRITE_ATTR_USERNAME = os.environ.get('LDAP_WRITE_ATTR_USERNAME') or 'uid'
    LDAP_WRITE_ATTR_EMAIL = os.environ.get('LDAP_WRITE_ATTR_EMAIL') or 'mail'
    LDAP_WRITE_ATTR_PASSWORD = os.environ.get('LDAP_WRITE_ATTR_PASSWORD') or 'userPassword'

    # LDAP configuration - used to log in to this instance
    LDAP_READ_ENABLE = os.environ.get('LDAP_READ_ENABLE', '0') in ('1', 'true', 'True')
    LDAP_READ_USER_FILTER = os.environ.get('LDAP_READ_USER_FILTER') or '(uid={username})'
    LDAP_READ_ATTR_USERNAME = os.environ.get('LDAP_READ_ATTR_USERNAME') or 'uid'
    LDAP_READ_ATTR_EMAIL = os.environ.get('LDAP_READ_ATTR_EMAIL') or 'mail'

    VERSION = _app_version()

    # How long to keep post voting data ( months )
    KEEP_LOCAL_VOTE_DATA_TIME = int(os.environ.get('KEEP_LOCAL_VOTE_DATA_TIME') or 6)
    KEEP_REMOTE_VOTE_DATA_TIME = int(os.environ.get('KEEP_REMOTE_VOTE_DATA_TIME') or 6)

    # Country Header sourcing
    COUNTRY_SOURCE_HEADER = os.environ.get('COUNTRY_SOURCE_HEADER') or ''
    # A local MaxMind-format country database (.mmdb), for sanctions screening of bitcoin checkouts
    GEOIP_COUNTRY_DB = os.environ.get('GEOIP_COUNTRY_DB') or ''
    # The reverse proxy's log of the maintenance pages it served, one JSON line each (app/maintenance_log.py)
    MAINTENANCE_LOG = os.environ.get('MAINTENANCE_LOG') or ''

    # render a post+replies to json and delete from DB after this many months
    ARCHIVE_POSTS = int(os.environ.get('ARCHIVE_POSTS') or 0)

    # How long to keep content in remote communities before automatically deleting posts. See 'class EditCommunityForm()' for allowed values
    DEFAULT_CONTENT_RETENTION = int(os.environ.get('DEFAULT_CONTENT_RETENTION') or -1)  # -1 = forever, no deletion

    # How long to keep bot content (that isn't stickied and has no replies), in months
    BOT_CONTENT_RETENTION = int(os.environ.get('BOT_CONTENT_RETENTION') or 6)  # -1 = forever, no deletion
    MICROBLOG_CONTENT_RETENTION = int(os.environ.get('MICROBLOG_CONTENT_RETENTION') or -1)  # -1 = forever, no deletion

    CONTENT_WARNING = int(os.environ.get('CONTENT_WARNING') or 0)

    TRANSLATE_ENDPOINT = os.environ.get('TRANSLATE_ENDPOINT') or ''
    TRANSLATE_KEY = os.environ.get('TRANSLATE_KEY') or ''

    ALLOW_AI_CRAWLERS = os.environ.get('ALLOW_AI_CRAWLERS') or False

    DETECT_AI_ENDPOINT = os.environ.get('DETECT_AI_ENDPOINT') or ''

    REDIS_MEMORY_LIMIT = int(os.environ.get('REDIS_MEMORY_LIMIT') or 200000000)

    VOTE_QUOTA = int(os.environ.get('VOTE_QUOTA') or 240)

    ANOOBIS = os.environ.get('ANOOBIS') or False
    ANOOBIS_DIFFICULTY_DESKTOP = int(os.environ.get('ANOOBIS_DIFFICULTY_DESKTOP') or 19)
    ANOOBIS_DIFFICULTY_MOBILE = int(os.environ.get('ANOOBIS_DIFFICULTY_MOBILE') or 12)
    # An optional classifier service (docs/anoobis-classifier.md) and where its likely-malicious verdicts are sent
    ANOOBIS_CLASSIFIER_URL = os.environ.get('ANOOBIS_CLASSIFIER_URL') or ''
    ANOOBIS_CLASSIFIER_TOKEN = os.environ.get('ANOOBIS_CLASSIFIER_TOKEN') or ''
    ANOOBIS_TARPIT_URL = os.environ.get('ANOOBIS_TARPIT_URL') or ''
    # An optional service that shrinks a picture over the size cap to fit it (docs/image-shrinker.md)
    IMAGE_SHRINKER_URL = os.environ.get('IMAGE_SHRINKER_URL') or ''
    IMAGE_SHRINKER_TOKEN = os.environ.get('IMAGE_SHRINKER_TOKEN') or ''

    RSS_FEEDS = os.environ.get('RSS_FEEDS') or False

    CHAN_DETECTION_ENDPOINT = os.environ.get('CHAN_DETECTION_ENDPOINT') or ''
