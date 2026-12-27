"""STATE_REDIS_URL: what the site keeps about visitors (scraper bans, honeypot hits, rate-limit counters) apart from the
Flask cache. In a cache Redis that evicts any key when full, a swarm of addresses could push out the bans and the
sign-in limits. Unset, it is CACHE_REDIS_URL.
"""
import importlib.util
import pathlib

import fakeredis
import pytest
from flask import Flask, g
from werkzeug.exceptions import Forbidden

import app as app_pkg
from app.onion_store import check_onion_store
from app.utils import block_honey_pot

CONFIG = pathlib.Path(__file__).resolve().parent.parent / 'config.py'
VISITOR = '203.0.113.9'


def fresh_config(monkeypatch, **env):
    """config.Config as a process with environment `env`, over the test environment, builds it. None unsets a name."""
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location('config_under_test', CONFIG)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Config


def test_unset_it_is_the_cache_redis(monkeypatch):
    config = fresh_config(monkeypatch, STATE_REDIS_URL=None, CACHE_REDIS_URL='redis://cache:6379/1')
    assert config.STATE_REDIS_URL == 'redis://cache:6379/1'
    assert config.RATELIMIT_STORAGE_OPTIONS['main'] == 'redis://cache:6379/1'


def test_set_the_rate_limiter_counts_there(monkeypatch):
    config = fresh_config(monkeypatch, STATE_REDIS_URL='redis://state:6379/3', CACHE_REDIS_URL='redis://cache:6379/1')
    assert config.STATE_REDIS_URL == 'redis://state:6379/3'
    assert config.RATELIMIT_STORAGE_OPTIONS['main'] == 'redis://state:6379/3'
    assert config.CACHE_REDIS_URL == 'redis://cache:6379/1'


def test_a_unix_socket_reaches_the_limiter_as_limits_reads_it(monkeypatch):
    config = fresh_config(monkeypatch, STATE_REDIS_URL='unix:///run/redis.sock?db=3')
    assert config.RATELIMIT_STORAGE_OPTIONS['main'] == 'redis+unix:///run/redis.sock?db=3'


def test_the_app_connects_its_state_client_to_it(app):
    kwargs = app_pkg.state_redis_client.connection_pool.connection_kwargs
    url = app.config['STATE_REDIS_URL']
    assert url.rsplit('/', 1)[1] == str(kwargs['db'])
    assert kwargs.get('host', '') in url or kwargs.get('path', '') in url


@pytest.fixture
def two_redises(monkeypatch):
    """Separate fakes for the cache and for the state, so a test can say which one was used."""
    cache_store, state_store = fakeredis.FakeRedis(decode_responses=True), fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(app_pkg, 'redis_client', cache_store)
    monkeypatch.setattr(app_pkg, 'state_redis_client', state_store)
    return cache_store, state_store


def test_honeypot_hits_and_the_ban_go_to_the_state_redis(app, site, two_redises):
    cache_store, state_store = two_redises
    client = app.test_client()
    for _ in range(3):
        client.get('/honey', environ_base={'REMOTE_ADDR': VISITOR})
    assert state_store.exists(f'ban:{VISITOR}')
    assert state_store.ttl(f'ban:{VISITOR}') == 86400 * 7 * 4
    assert state_store.zcard(f'honeypot:{VISITOR}') == 3
    assert [*cache_store.scan_iter('honeypot:*'), *cache_store.scan_iter('ban:*')] == []


def test_a_ban_is_read_from_the_state_redis(app, site, two_redises):
    cache_store, state_store = two_redises
    site.honeypot = True
    with app.test_request_context('/', environ_base={'REMOTE_ADDR': VISITOR}):
        g.site = site
        cache_store.set(f'ban:{VISITOR}', 1)
        block_honey_pot()   # a ban only the cache holds is not one
        state_store.set(f'ban:{VISITOR}', 1)
        with pytest.raises(Forbidden):
            block_honey_pot()


def a_config(**values):
    """An app holding only the settings that check_onion_store reads."""
    checked = Flask('checked')
    checked.config.update({'ONION_PROXY_IP': '10.89.0.2', 'CACHE_TYPE': 'FileSystemCache',
                           'CACHE_REDIS_URL': 'redis://cache-redis:6379/0', 'CELERY_BROKER_URL': 'redis://redis:6379/0',
                           'ONION_REDIS_URL': 'redis://onion-redis:6379/0', **values})
    return checked


def test_an_onion_store_on_the_state_redis_is_refused(caplog):
    """The state Redis may persist to disk, so the onion store may not share it."""
    assert not check_onion_store(a_config(STATE_REDIS_URL='redis://state-redis:6379/3',
                                          ONION_REDIS_URL='redis://state-redis:6379/5'))
    assert 'STATE_REDIS_URL' in caplog.text


def test_an_onion_store_apart_from_every_redis_passes(caplog):
    assert check_onion_store(a_config(STATE_REDIS_URL='redis://state-redis:6379/3'))
    assert caplog.records == []


def test_a_config_without_it_is_checked_against_the_cache_redis(caplog):
    """A config with no STATE_REDIS_URL key still starts."""
    assert not check_onion_store(a_config(ONION_REDIS_URL='redis://cache-redis:6379/5'))
    assert 'CACHE_REDIS_URL' in caplog.text
