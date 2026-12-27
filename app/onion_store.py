"""Onion state lives in a RAM-only Redis.

The main Redis (`CACHE_REDIS_URL`) persists to disk, so the state kept for an onion request is never written there. It
goes to `app.onion_redis_client` (`ONION_REDIS_URL`) instead, which the operator must run with no persistence and no
volume, so that a reboot forgets it. (A task the request queues still goes to the Celery broker.)

- `request_redis()` is the store for state a request writes on behalf of its visitor, such as the vote quota, the
  AI-detection tally, the feed cache and a settings import. `read_other_store` reads the other one.
- `OnionRoutedStorage` is the rate limiter's storage, which routes buckets the same way.
- When the onion store is down, an onion action that needs it answers a 503 (`onion_store_needed`); browsing does not
  need it (`onion_store_optional`), and onion rate limits are counted in this process's memory.
"""
from __future__ import annotations

from contextlib import contextmanager
from time import monotonic
from urllib.parse import urlsplit

from flask import abort, current_app, jsonify, make_response
from flask_babel import _
from limits.storage import MemoryStorage, Storage, storage_from_string
from markupsafe import escape
from redis.exceptions import ConnectionError as RedisConnectionError, RedisError

import app.extensions as app_pkg
from app.log_scrub import ONION_SAFE
from app.onion import is_api_path, is_onion_request, single_address

ONION_ROUTED_SCHEME = 'onion-routed'
FALLBACK_WARNING_SECONDS = 60       # the limiter's onion fallback says so at most this often per process


def request_redis():
    """The Redis for the state this request keeps for its visitor: the RAM-only onion store on the onion, the main
    Redis otherwise (and outside a request)."""
    return app_pkg.onion_redis_client if is_onion_request() else app_pkg.redis_client


def onion_configured(config=None) -> bool:
    """Whether this site has an onion at all: `ONION_PROXY_IP` names the proxy onion requests arrive through."""
    return single_address((config if config is not None else current_app.config).get('ONION_PROXY_IP')) is not None


LOOPBACK = {'localhost', '127.0.0.1', '::1'}


def redis_server(url: str) -> tuple:
    """Which Redis server a URL names, whatever database, password or spelling: ('unix', socket path) or
    (host, port), with the loopback names as one host."""
    parts = urlsplit(url.replace('redis+unix://', 'unix://'))
    if parts.scheme == 'unix':
        return 'unix', parts.path
    host = (parts.hostname or 'localhost').lower()
    return 'localhost' if host in LOOPBACK else host, parts.port or 6379


def check_onion_store(app) -> bool:
    """At startup, for a site with an onion: whether `ONION_REDIS_URL` names a Redis of its own. One on the server of
    `CACHE_REDIS_URL`, `STATE_REDIS_URL` or `CELERY_BROKER_URL` would put the onion's keys in a dump.rdb: that is logged
    as an ERROR, and on False the caller treats the onion store as down. A Redis Flask cache on the broker's server is
    only warned about."""
    config = app.config
    if not onion_configured(config):
        return True
    if 'redis' in str(config.get('CACHE_TYPE', '')).lower() and \
            redis_server(config['CACHE_REDIS_URL']) == redis_server(config['CELERY_BROKER_URL']):
        app.logger.warning(f"CACHE_TYPE is {config['CACHE_TYPE']}: the onion's cache writes go to the main Redis, "
                           'which persists to disk. Use a FileSystemCache in /dev/shm, or a RAM-only Redis of its own.')
    onion = redis_server(config['ONION_REDIS_URL'])
    shared = [name for name in ('CACHE_REDIS_URL', 'STATE_REDIS_URL', 'CELERY_BROKER_URL')
              if redis_server(config.get(name) or config['CACHE_REDIS_URL']) == onion]
    if shared:
        app.logger.error(f"ONION_REDIS_URL is on the same Redis server as {' and '.join(shared)}, which persists to "
                         'disk: the onion store is treated as down until it has a Redis of its own.')
        return False
    return True


class RefusedOnionStore:
    """The onion client when `check_onion_store` refused ONION_REDIS_URL: every command raises, as a Redis that is down
    does, so nothing reaches the main Redis."""

    def __getattr__(self, name):
        def refused(*args, **kwargs):
            raise RedisConnectionError('the onion store shares the main Redis (see the startup log)')
        return refused


def read_other_store(read, default):
    """`read(store)` on the store this request does not keep its state in, so that a per-account tally kept per store
    (vote quota, AI-detection streak) adds up across clearnet and the onion.

    - On the onion it reads the main Redis, and never writes to it; an error is raised.
    - On clearnet it reads the onion store, and gives `default` when that is down or there is no onion."""
    if is_onion_request():
        return read(app_pkg.redis_client)
    if not onion_configured():
        return default
    try:
        return read(app_pkg.onion_redis_client)
    except RedisError:
        current_app.logger.warning('onion store unavailable, its tally skipped', extra=ONION_SAFE)
        return default


def onion_store_unavailable():
    """The answer to an onion action that needs the onion store while it is down: a 503, "Please try again shortly."
    JSON in the alpha API's shape on an API path, a short page otherwise."""
    message = _('Please try again shortly.')
    if is_api_path():
        response = jsonify({'code': 503, 'message': message, 'status': 'Service Unavailable'})
        response.status_code = 503
    else:
        response = make_response(f'<!doctype html><html><head><meta charset="utf-8"><title>{escape(message)}</title>'
                                 f'</head><body><p>{escape(message)}</p></body></html>', 503)
        response.headers['Content-Type'] = 'text/html; charset=utf-8'
    response.headers['Retry-After'] = '30'
    return response


@contextmanager
def onion_store_needed():
    """Around an onion action that cannot go ahead without the onion store (login, registration, the proof-of-work and
    wait step, a vote's quota): a RedisError on an onion request is answered with `onion_store_unavailable()`. On
    clearnet the error is raised."""
    try:
        yield
    except RedisError:
        if not is_onion_request():
            raise
        current_app.logger.warning('onion store unavailable', extra=ONION_SAFE)
        abort(onion_store_unavailable())


@contextmanager
def onion_store_optional():
    """Around onion state a page can do without (a cache, a tally): a RedisError on an onion request is logged and the
    rest of the block skipped. On clearnet the error is raised."""
    try:
        yield
    except RedisError:
        if not is_onion_request():
            raise
        current_app.logger.warning('onion store unavailable', extra=ONION_SAFE)


class OnionRoutedStorage(Storage):
    """Flask-Limiter's storage: an onion request's buckets in the onion store, everything else in the main one. Routed
    by the request, not the bucket's key, so a limit with its own key function is routed too.

    Config: `RATELIMIT_STORAGE_URI = 'onion-routed://'` and `RATELIMIT_STORAGE_OPTIONS` naming the `main` and `onion`
    storage URIs, and `onion_options` for the onion's. If the onion storage raises, onion buckets are counted in this
    process's memory until it answers again; the main storage's errors reach Flask-Limiter."""

    STORAGE_SCHEME = [ONION_ROUTED_SCHEME]

    def __init__(self, uri: str | None = None, *, main: str, onion: str, onion_options: dict | None = None, clock=monotonic,
                 **options):
        super().__init__(uri, **options)
        self.main = storage_from_string(main)
        self.onion = storage_from_string(onion, **(onion_options or {}))
        self.clock = clock
        self.fallback_warned_at: float | None = None
        self.onion_fallback: MemoryStorage | None = None   # made on the first failure: it starts a timer thread

    @property
    def base_exceptions(self):
        """The main storage's errors, which Flask-Limiter handles; the onion's are handled in `_onion`."""
        return self.main.base_exceptions

    def _onion(self, method: str, *args):
        """Call `method` on the onion storage, or on this process's memory when that storage raises. Never on the main
        one, which persists to disk.
        """
        try:
            return getattr(self.onion, method)(*args)
        except self.onion.base_exceptions:
            now = self.clock()
            if self.fallback_warned_at is None or now - self.fallback_warned_at >= FALLBACK_WARNING_SECONDS:
                self.fallback_warned_at = now
                current_app.logger.warning('onion rate-limit store unavailable, counting in memory', extra=ONION_SAFE)
            if self.onion_fallback is None:
                self.onion_fallback = MemoryStorage()
            return getattr(self.onion_fallback, method)(*args)

    def _route(self, method: str, *args):
        """Call `method` on the storage this request's buckets belong in."""
        if is_onion_request():
            return self._onion(method, *args)
        return getattr(self.main, method)(*args)

    def incr(self, key: str, expiry: int, amount: int = 1) -> int:
        """Count a hit in the request's storage."""
        return self._route('incr', key, expiry, amount)

    def get(self, key: str) -> int:
        """A bucket's count in the request's storage."""
        return self._route('get', key)

    def get_expiry(self, key: str) -> float:
        """When a bucket ends, from the request's storage."""
        return self._route('get_expiry', key)

    def clear(self, key: str) -> None:
        """Forget a bucket in the request's storage."""
        return self._route('clear', key)

    def check(self) -> bool:
        """Whether the main storage answers: what Flask-Limiter's fallback, were it on, would ask."""
        return self.main.check()

    def reset(self) -> int | None:
        """Both storages emptied, as Flask-Limiter's reset() asks of one."""
        counts = [self.main.reset(), self.onion.reset()]
        return sum(count or 0 for count in counts)
