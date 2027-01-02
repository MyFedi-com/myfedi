"""The admin home's usage counts for the last 24 hours (app/usage_stats.py): anonymous visitors by browser or app and
by kind of page, signed-in users seen, honeypot hits, and fediverse servers sent to the login page.

An anonymous visitor is a unique address that loaded a page signed out and did not sign in from there. NOW is half an
hour into a day, so the window reaches into the day before.
"""
import logging
import re
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import fakeredis
import pytest
import redis as redis_lib
from flask import Response, g, request
from flask_login import login_user, logout_user
from redis import RedisError

import app as app_pkg
import app.usage_stats as usage_stats
from app import db
from app.clock import utcnow
from app.models import CmsPage, Site, SiteDomain
from app.maintenance_log import MaintenanceUsage
from app.usage_stats import AGENT_KEY, ANON_KEY, CHALLENGED_KEY, CMS_PAGE, NO_AGENT, OTHER, SCRIPT_AGENT_KEY, SCRIPT_KEY, \
    REDIRECT_STATUSES, SIGNED_IN_KEY, TTL_SECONDS, VIEWS_KEY, AgentUsage, AnonymousUsage, address_digest, agent_family, \
    anonymous_usage_24h, hour_bucket, keep_window_warm, record_script_run, record_visit, users_seen_24h, window_buckets
from tests.conftest import forget_login
from tests.factories import grant_permission, limit_role, make_instance, make_user, staff_role

pytestmark = pytest.mark.usefixtures('site')

NOW = datetime(2026, 3, 1, 0, 30)   # half an hour into a day
HOUR = hour_bucket(NOW)
CHROME = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
FIREFOX = 'Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0'
MASTODON = 'http.rb/5.2.0 (Mastodon/4.3.2; +https://mastodon.example/)'


@pytest.fixture(autouse=True)
def warmed(monkeypatch):
    """keep_window_warm is tested on its own; elsewhere it has just run."""
    monkeypatch.setattr(usage_stats, '_last_warmed', usage_stats.time.monotonic())


@pytest.fixture
def redis(app, db_session):
    """The suite's Redis with no usage keys, before and after the test."""
    client = app_pkg.redis_client
    if client is None:   # pragma: no cover - the suite always runs with Redis
        pytest.skip('no Redis')

    def clear():
        stale = client.keys('usage:*')
        if stale:
            client.delete(*stale)
    clear()
    yield client
    clear()


@pytest.fixture
def local():
    """The home instance's row."""
    return make_instance('test.piefed.local')


def page(status=200, mimetype='text/html'):
    """A response to hand to record_visit."""
    return Response('<p>hi</p>', status=status, mimetype=mimetype)


def visit(app, address='203.0.113.7', user=None, response=None, user_agent=CHROME, when=NOW, path='/', method='GET'):
    """record_visit for one `method` request for `path` from `address`, signed in as `user` or signed out."""
    response = response or page()
    with app.test_request_context(path, method=method, environ_base={'REMOTE_ADDR': address},
                                  headers={'User-Agent': user_agent}):
        if user is not None:
            login_user(user)
        else:
            logout_user()
        with patch('app.usage_stats.utcnow', return_value=when):
            assert record_visit(response) is response


def ran_script(app, address='203.0.113.7', user=None, user_agent=CHROME, when=NOW):
    """record_script_run for one beacon from `address`, signed in as `user` or signed out."""
    with app.test_request_context('/usage/script', method='POST', environ_base={'REMOTE_ADDR': address},
                                  headers={'User-Agent': user_agent}):
        if user is not None:
            login_user(user)
        else:
            logout_user()
        with patch('app.usage_stats.utcnow', return_value=when):
            record_script_run()


def broken_redis():
    """A Redis that is down: every call raises RedisError."""
    class Broken:
        def pipeline(self, transaction):
            raise RedisError('down')

        def hexists(self, key, field):
            raise RedisError('down')
    return Broken()


def test_an_address_is_counted_as_a_keyed_hash(app):
    with app.app_context():
        digest = address_digest('203.0.113.7')
        assert re.fullmatch('[0-9a-f]{32}', digest)
        assert digest == address_digest(' 203.0.113.7 ')
        assert digest != address_digest('203.0.113.8')
        with patch.dict(app.config, {'SECRET_KEY': b'another key'}):
            assert address_digest('203.0.113.7') != digest


def test_an_ipv6_client_is_counted_by_its_64(app):
    with app.app_context():
        assert address_digest('2001:db8:1:2::1') == address_digest('2001:db8:1:2:ffff::9')
        assert address_digest('2001:db8:1:2::1') != address_digest('2001:db8:1:3::1')


def test_an_ipv4_mapped_address_is_its_ipv4_address(app):
    with app.app_context():
        assert address_digest('::ffff:203.0.113.7') == address_digest('203.0.113.7')


@pytest.mark.parametrize('address', ['', 'not an address', '203.0.113'])
def test_no_address_or_a_bad_one_has_no_digest(app, address):
    with app.app_context():
        assert address_digest(address) is None


def test_the_window_is_this_hour_and_the_23_before_it():
    buckets = window_buckets(NOW)
    assert len(buckets) == 24 == len(set(buckets))
    assert buckets[0] == '2026030100'
    assert buckets[1] == '2026022823'
    assert buckets[-1] == '2026022801'


@pytest.mark.parametrize('user_agent, family', [
    (CHROME, 'Chrome 131 / Windows'),
    (FIREFOX, 'Firefox 133 / Linux'),
    ('Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) '
     'Version/18.1 Mobile/15E148 Safari/604.1', 'Mobile Safari 18 / iOS'),
    (MASTODON, 'Mastodon (fediverse)'),
    ('Misskey/2024.11.0 (https://misskey.example)', 'Misskey (fediverse)'),
    # Misskey's forks name themselves
    ('Catodon/24.10.0 (https://catodon.example)', 'Catodon (fediverse)'),
    ('CherryPick/4.11.1 (https://cherrypick.example)', 'CherryPick (fediverse)'),
    ('Foundkey/13.0.0 (https://foundkey.example)', 'Foundkey (fediverse)'),
    ('Iceshrimp.NET/2024.1 (https://iceshrimp.example)', 'Iceshrimp.NET (fediverse)'),
    # Friendica names itself without a slash
    ("Friendica 'Yellow Archangel' 2024.12-1576; https://friendica.example/", 'Friendica (fediverse)'),
    ('FriendicaFan/1.0', 'FriendicaFan'),   # a name that only begins with one is not that software
    ('python-requests/2.32.3', 'Python Requests 2'),
    ('Mozilla/5.0', 'Mozilla'),
    ('', NO_AGENT),
    ('   ', NO_AGENT),
    ('???', OTHER),
    ('x' * 100 + '/1.0', 'x' * 40),
])
def test_a_user_agent_is_grouped_by_its_family(user_agent, family):
    assert agent_family(user_agent) == family


def test_a_browser_without_a_known_system_is_named_alone():
    with patch('app.usage_stats.parse_user_agent') as parse:
        parse.return_value.user_agent.family = 'Chrome'
        parse.return_value.user_agent.major = None
        parse.return_value.os = None
        assert agent_family('anything') == 'Chrome'


def test_a_long_family_is_cut_short():
    with patch('app.usage_stats.parse_user_agent') as parse:
        parse.return_value.user_agent.family = 'B' * 200
        parse.return_value.user_agent.major = '1'
        parse.return_value.os.family = 'Other'
        assert agent_family('anything') == ('B' * 200 + ' 1')[:80]


def test_a_signed_out_page_view_is_counted_as_anonymous_with_its_family(app, redis):
    visit(app)
    visit(app)   # the same address again: one address, two pages
    assert redis.pfcount(ANON_KEY.format(hour=HOUR)) == 1
    assert redis.pfcount(AGENT_KEY.format(hour=HOUR, agent='Chrome 131 / Windows')) == 1
    assert redis.hgetall(VIEWS_KEY.format(hour=HOUR)) == {'Chrome 131 / Windows': '2'}
    assert redis.exists(SIGNED_IN_KEY.format(hour=HOUR)) == 0
    for key in (ANON_KEY.format(hour=HOUR), AGENT_KEY.format(hour=HOUR, agent='Chrome 131 / Windows'),
                VIEWS_KEY.format(hour=HOUR)):
        assert 0 < redis.ttl(key) <= TTL_SECONDS


def test_no_address_is_kept(app, redis):
    """A HyperLogLog keeps registers, not elements: neither the address nor its hash is in Redis."""
    visit(app)
    with app.app_context():
        digest = address_digest('203.0.113.7')
    raw = redis_lib.Redis(connection_pool=redis_lib.ConnectionPool(
        **{**redis.connection_pool.connection_kwargs, 'decode_responses': False}))
    keys = raw.keys(b'usage:*')
    assert len(keys) == 5   # the anonymous and family HyperLogLogs, and three hashes:
    # families, kinds of page, and kinds of page by family
    for key in keys:
        value = raw.dump(key)
        assert b'203.0.113.7' not in value and digest.encode() not in value


def test_a_signed_in_request_is_counted_as_signed_in(app, redis, local):
    user = make_user(local, 'reader', local=True)
    db.session.commit()
    visit(app, user=user, response=page(mimetype='application/json'))   # any signed-in request, not just a page
    assert redis.pfcount(SIGNED_IN_KEY.format(hour=HOUR)) == 1
    assert 0 < redis.ttl(SIGNED_IN_KEY.format(hour=HOUR)) <= TTL_SECONDS
    assert redis.keys('usage:*') == [SIGNED_IN_KEY.format(hour=HOUR)]


@pytest.mark.parametrize('response', [page(status=404), page(status=500), page(mimetype='application/activity+json'),
                                      page(mimetype='application/json'), page(mimetype='text/css'),
                                      page(mimetype='application/rss+xml'), page(status=302), page(status=301),
                                      page(status=304), page(status=204), page(status=206)])
def test_only_a_page_served_counts_as_a_visit(app, redis, response):
    """A redirect is not a page: a crawler sent to the login page would count twice."""
    visit(app, response=response)
    assert redis.keys('usage:*') == []


@pytest.mark.parametrize('method', ['POST', 'HEAD', 'PUT'])
def test_only_a_get_counts_as_a_visit(app, redis, method):
    """Deliveries to the inbox are POSTs, answered 200 with an empty text/html body, so they would make fediverse
    software the largest visitor.
    """
    visit(app, method=method, path='/inbox', user_agent=MASTODON)
    assert redis.keys('usage:*') == []


def test_the_bot_challenge_is_not_a_page_but_its_address_is_noted(app, redis):
    visit(app, path='/anoobis?next=/c/news')
    visit(app, path='/anoobis?next=/c/news')
    assert redis.keys('usage:*') == [CHALLENGED_KEY.format(hour=HOUR)]
    assert redis.pfcount(CHALLENGED_KEY.format(hour=HOUR)) == 1
    assert 0 < redis.ttl(CHALLENGED_KEY.format(hour=HOUR)) <= TTL_SECONDS


@pytest.mark.parametrize('kwargs', [{'response': page(status=403)}, {'method': 'HEAD'}])
def test_a_challenge_not_served_is_not_noted(app, redis, kwargs):
    visit(app, path='/anoobis?next=/c/news', **kwargs)
    assert redis.keys('usage:*') == []


def test_a_signed_in_member_on_the_challenge_counts_as_signed_in(app, redis, local):
    user = make_user(local, 'reader', local=True)
    db.session.commit()
    visit(app, user=user, path='/anoobis?next=/c/news')
    assert redis.keys('usage:*') == [SIGNED_IN_KEY.format(hour=HOUR)]


@pytest.mark.parametrize('path', ['/health', '/health2'])
def test_an_uptime_check_is_not_a_page_view(app, redis, path):
    """The health endpoints answer monitors 200 with a text/html body."""
    visit(app, path=path)
    assert redis.keys('usage:*') == []


@pytest.mark.parametrize('user_agent', ['Googlebot/2.1', 'meta-externalagent/1.1', 'Mozilla/5.0 (compatible; bingbot)'])
def test_a_crawler_that_says_so_is_not_a_visitor(app, redis, user_agent):
    visit(app, user_agent=user_agent)
    assert redis.keys('usage:*') == []


@pytest.mark.parametrize('kwargs', [{}, {'path': '/anoobis?next=/c/news'}, {'member': True}])
def test_no_address_records_nothing(app, redis, local, kwargs):
    """An onion request has no address of its own (app.get_ip_address answers ''): not as a page view, a challenge
    served, or a member's request."""
    if kwargs.pop('member', False):
        kwargs['user'] = make_user(local, 'reader', local=True)
        db.session.commit()
    with patch('app.get_ip_address', return_value=''):
        visit(app, **kwargs)
    assert redis.keys('usage:*') == []


def test_without_redis_a_visit_records_nothing(app, monkeypatch):
    monkeypatch.setattr(app_pkg, 'redis_client', None)
    visit(app)   # and the response goes out unchanged


def test_a_redis_failure_is_logged_and_the_response_goes_out(app, monkeypatch, caplog):
    monkeypatch.setattr(app_pkg, 'redis_client', broken_redis())
    with caplog.at_level(logging.WARNING):
        visit(app)
    assert 'usage stats: could not record a visit: down' in caplog.text


def test_families_past_the_hours_limit_count_as_other(app, redis, monkeypatch):
    monkeypatch.setattr(usage_stats, 'AGENTS_PER_HOUR', 2)
    visit(app, address='203.0.113.1', user_agent=CHROME)
    visit(app, address='203.0.113.2', user_agent=FIREFOX)
    visit(app, address='203.0.113.3', user_agent=MASTODON)             # a third family: Other
    visit(app, address='203.0.113.4', user_agent='curl/8.5.0')         # and a fourth
    visit(app, address='203.0.113.5', user_agent=CHROME)               # a family already kept still counts by name
    assert redis.hgetall(VIEWS_KEY.format(hour=HOUR)) == {'Chrome 131 / Windows': '2', 'Firefox 133 / Linux': '1',
                                                          OTHER: '2'}
    assert redis.pfcount(AGENT_KEY.format(hour=HOUR, agent=OTHER)) == 2
    assert redis.pfcount(ANON_KEY.format(hour=HOUR)) == 5


def test_the_limit_is_per_hour(app, redis, monkeypatch):
    monkeypatch.setattr(usage_stats, 'AGENTS_PER_HOUR', 1)
    visit(app, user_agent=CHROME)
    visit(app, user_agent=FIREFOX, when=NOW + timedelta(hours=1))
    assert redis.hgetall(VIEWS_KEY.format(hour=hour_bucket(NOW + timedelta(hours=1)))) == {'Firefox 133 / Linux': '1'}


def test_the_hook_records_a_real_request(app, redis, local):
    """Wired in as an after_request hook: a signed-out page, then the admin home signed in, from one address."""
    forget_login()
    client = app.test_client()
    assert client.get('/about', environ_base={'REMOTE_ADDR': '198.51.100.4'},
                      headers={'User-Agent': FIREFOX}).status_code == 200
    now = utcnow()
    assert anonymous_usage_24h(now).visitors == 1

    admin = make_user(local, 'theadmin', local=True)
    db.session.commit()
    g.admin_ids = [admin.id]
    with client.session_transaction() as session:
        session['_user_id'] = str(admin.id)
        session['_fresh'] = True
    forget_login()   # the signed-out request above left its anonymous user behind
    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.get('/admin/', environ_base={'REMOTE_ADDR': '198.51.100.4'})
    usage = anonymous_usage_24h(utcnow())
    assert usage.visitors == 0   # it signed in, so it is no longer anonymous
    assert usage.page_views == 1 and usage.agents == [AgentUsage('Firefox 133 / Linux', 1, 0, 1, (('main.about_page', 1),))]


def test_the_windows_keys_are_touched_at_most_every_few_minutes(monkeypatch):
    redis = MagicMock()
    redis.pipeline.return_value.execute.return_value = [['Chrome 131 / Windows']] + [[]] * 23
    clock = iter([1000.0, 1100.0, 1400.0])
    monkeypatch.setattr(usage_stats.time, 'monotonic', lambda: next(clock))
    monkeypatch.setattr(usage_stats, '_last_warmed', None)

    keep_window_warm(redis, NOW)
    keys = redis.touch.call_args.args
    # the hourly keys; then for the one family its own three, and as the mock answers it for the solvers too, their one
    assert len(keys) == 24 * (5 + 6 + len(usage_stats.VERDICT_ROWS)) + 3 + 1
    assert {ANON_KEY.format(hour=HOUR), SIGNED_IN_KEY.format(hour=HOUR), VIEWS_KEY.format(hour=HOUR),
            SCRIPT_KEY.format(hour=HOUR), CHALLENGED_KEY.format(hour=HOUR),
            usage_stats.VERDICTS_KEY.format(hour=HOUR), usage_stats.TRAP_KEY.format(hour=HOUR),
            usage_stats.TRAP_HITS_KEY.format(hour=HOUR),
            usage_stats.VERDICT_CLASS_KEY.format(hour=HOUR, cls='likely-malicious'),
            AGENT_KEY.format(hour=HOUR, agent='Chrome 131 / Windows'),
            SCRIPT_AGENT_KEY.format(hour=HOUR, agent='Chrome 131 / Windows'),
            usage_stats.AGENT_PAGES_KEY.format(hour=HOUR, agent='Chrome 131 / Windows'),
            ANON_KEY.format(hour='2026022801')} <= set(keys)

    keep_window_warm(redis, NOW)   # 100 s later: not again
    assert redis.touch.call_count == 1
    keep_window_warm(redis, NOW)   # 400 s after the first: again
    assert redis.touch.call_count == 2


def test_a_visit_keeps_the_window_warm(app, redis, monkeypatch):
    monkeypatch.setattr(usage_stats, '_last_warmed', None)
    with patch('app.usage_stats.keep_window_warm', wraps=keep_window_warm) as warm:
        visit(app)
    warm.assert_called_once()
    assert usage_stats._last_warmed is not None


def test_a_process_started_just_after_boot_still_warms_at_once(monkeypatch):
    # time.monotonic() counts from boot, so 10 s after it a "never" stored as 0.0 would read as warmed 10 s ago
    redis = MagicMock()
    redis.pipeline.return_value.execute.return_value = [[]] * 24
    monkeypatch.setattr(usage_stats.time, 'monotonic', lambda: 10.0)
    monkeypatch.setattr(usage_stats, '_last_warmed', None)
    keep_window_warm(redis, NOW)
    redis.touch.assert_called_once()
    assert usage_stats._last_warmed == 10.0


def test_anonymous_visitors_are_unique_and_exclude_those_who_signed_in(app, redis, local):
    user = make_user(local, 'reader', local=True)
    db.session.commit()
    for address in ('203.0.113.1', '203.0.113.2', '203.0.113.2', '203.0.113.3'):
        visit(app, address=address)
    visit(app, address='203.0.113.1', when=NOW - timedelta(hours=5))   # the same address in another hour: still one
    visit(app, address='203.0.113.3', user=user, when=NOW - timedelta(hours=20))   # signed in there: not anonymous
    usage = anonymous_usage_24h(NOW)
    assert usage.visitors == 2
    assert usage.page_views == 5
    assert usage.hours == 2


def test_the_window_is_the_last_24_hours(app, redis):
    visit(app, address='203.0.113.1', when=NOW - timedelta(hours=23))   # the window's first hour
    visit(app, address='203.0.113.2', when=NOW - timedelta(hours=24))   # the hour before it
    visit(app, address='203.0.113.3', when=NOW + timedelta(hours=1))    # not yet
    usage = anonymous_usage_24h(NOW)
    assert (usage.visitors, usage.page_views, usage.hours) == (1, 1, 1)


def test_a_sign_in_outside_the_window_does_not_count(app, redis, local):
    user = make_user(local, 'reader', local=True)
    db.session.commit()
    visit(app, address='203.0.113.1')
    visit(app, address='203.0.113.1', user=user, when=NOW - timedelta(hours=30))
    assert anonymous_usage_24h(NOW).visitors == 1


def test_no_visits_count_none(app, redis):
    assert anonymous_usage_24h(NOW) == AnonymousUsage(0, 0, 0, 0, 0, [])


def test_the_window_ends_now_by_default(app, redis):
    with patch('app.usage_stats.utcnow', return_value=NOW):
        visit(app)
        assert anonymous_usage_24h().visitors == 1


def test_families_are_listed_by_pages_with_their_unique_addresses(app, redis):
    for address in ('203.0.113.1', '203.0.113.2', '203.0.113.3'):   # a rotating crawler: one page per address
        visit(app, address=address, user_agent=CHROME)
    for _ in range(4):                                               # a reader: four pages from one address
        visit(app, address='198.51.100.9', user_agent=FIREFOX, when=NOW - timedelta(hours=2))
    visit(app, address='198.51.100.10', user_agent=MASTODON)
    ran_script(app, address='198.51.100.9', user_agent=FIREFOX, when=NOW - timedelta(hours=2))
    assert anonymous_usage_24h(NOW).agents == [AgentUsage('Firefox 133 / Linux', 1, 1, 4, (('main.index', 4),)),
                                               AgentUsage('Chrome 131 / Windows', 3, 0, 3, (('main.index', 3),)),
                                               AgentUsage('Mastodon (fediverse)', 1, 0, 1, (('main.index', 1),))]


def test_only_the_families_with_the_most_pages_are_listed(app, redis, monkeypatch):
    monkeypatch.setattr(usage_stats, 'AGENTS_SHOWN', 2)
    visit(app, user_agent=CHROME)
    visit(app, user_agent=CHROME)
    visit(app, user_agent=MASTODON)
    visit(app, user_agent=FIREFOX)   # a tie with Mastodon on pages: by name
    usage = anonymous_usage_24h(NOW)
    assert [row.agent for row in usage.agents] == ['Chrome 131 / Windows', 'Firefox 133 / Linux']
    assert usage.page_views == 4   # the total counts every family


def test_a_redis_answering_bytes_is_read_as_text(app, monkeypatch):
    monkeypatch.setattr(app_pkg, 'redis_client', fakeredis.FakeRedis())   # decode_responses off
    visit(app)
    assert anonymous_usage_24h(NOW).agents == [AgentUsage('Chrome 131 / Windows', 1, 0, 1, (('main.index', 1),))]


def test_without_redis_the_count_is_unknown(app, monkeypatch):
    monkeypatch.setattr(app_pkg, 'redis_client', None)
    assert anonymous_usage_24h(NOW) is None


def test_a_redis_failure_makes_the_count_unknown(app, monkeypatch, caplog):
    monkeypatch.setattr(app_pkg, 'redis_client', broken_redis())
    with app.app_context(), caplog.at_level(logging.WARNING):
        assert anonymous_usage_24h(NOW) is None
    assert 'usage stats: could not count anonymous visitors: down' in caplog.text


def test_visitors_that_ran_the_script_and_addresses_turned_away(app, redis, local):
    user = make_user(local, 'reader', local=True)
    db.session.commit()
    for address in ('203.0.113.1', '203.0.113.2', '203.0.113.3'):
        visit(app, address=address)
    ran_script(app, address='203.0.113.1')
    ran_script(app, address='203.0.113.2', when=NOW - timedelta(hours=3))
    visit(app, address='203.0.113.2', user=user)   # signed in later: no longer anonymous, nor counted here
    for address in ('192.0.2.1', '192.0.2.2', '203.0.113.3'):   # challenged; one of them then got a page
        visit(app, address=address, path='/anoobis?next=/c/news')
    usage = anonymous_usage_24h(NOW)
    assert (usage.visitors, usage.ran_script, usage.turned_away) == (2, 1, 2)


def test_a_script_run_is_counted_under_the_family_its_pages_counted_under(app, redis):
    visit(app)
    ran_script(app)
    ran_script(app)
    assert redis.pfcount(SCRIPT_KEY.format(hour=HOUR)) == 1
    assert redis.pfcount(SCRIPT_AGENT_KEY.format(hour=HOUR, agent='Chrome 131 / Windows')) == 1
    for key in (SCRIPT_KEY.format(hour=HOUR), SCRIPT_AGENT_KEY.format(hour=HOUR, agent='Chrome 131 / Windows')):
        assert 0 < redis.ttl(key) <= TTL_SECONDS


def test_a_script_run_of_a_family_not_kept_this_hour_counts_as_other(app, redis):
    """A family with no page views this hour (capped, or the hour turned since the page) does not get a key."""
    ran_script(app, user_agent=FIREFOX)
    assert redis.pfcount(SCRIPT_AGENT_KEY.format(hour=HOUR, agent=OTHER)) == 1
    assert redis.exists(SCRIPT_AGENT_KEY.format(hour=HOUR, agent='Firefox 133 / Linux')) == 0


def test_a_signed_in_script_run_is_not_counted(app, redis, local):
    user = make_user(local, 'reader', local=True)
    db.session.commit()
    ran_script(app, user=user)
    assert redis.keys('usage:*') == []


def test_a_script_run_without_an_address_or_redis_records_nothing(app, redis, monkeypatch):
    with patch('app.get_ip_address', return_value=''):
        ran_script(app)
    assert redis.keys('usage:*') == []
    monkeypatch.setattr(app_pkg, 'redis_client', None)
    ran_script(app)


def test_a_redis_failure_on_a_script_run_is_logged(app, monkeypatch, caplog):
    monkeypatch.setattr(app_pkg, 'redis_client', broken_redis())
    with caplog.at_level(logging.WARNING):
        ran_script(app)
    assert 'usage stats: could not record a script run: down' in caplog.text


def test_the_beacon_route_records_a_script_run(app, redis, local):
    forget_login()
    client = app.test_client()
    assert client.get('/about', environ_base={'REMOTE_ADDR': '198.51.100.4'},
                      headers={'User-Agent': FIREFOX}).status_code == 200
    response = client.post('/usage/script', environ_base={'REMOTE_ADDR': '198.51.100.4'},
                           headers={'User-Agent': FIREFOX})
    assert response.status_code == 204 and response.data == b''
    usage = anonymous_usage_24h(utcnow())
    assert (usage.visitors, usage.ran_script, usage.page_views) == (1, 1, 1)   # the beacon is not a page


@pytest.mark.parametrize('template', ['base.html', 'ui/modern/base.html'])
def test_the_page_frames_load_the_beacon_only_on_a_visit(template):
    """Read from the template source: both page frames include usage_beacon.js only where usage_stats.usage_beacon says
    the page is a visit.
    """
    source = open(f'app/templates/{template}').read()
    found = re.search(r'{% if usage_beacon\(\) -%}\s*{#-[^#]*-#}\s*<script type="module" '
                      r'src="{{ url_for\(\'static\', filename=\'js/usage_beacon.js\'[^>]*id="usage-beacon" '
                      r'data-url="{{ url_for\(\'main.usage_script\'\) }}"></script>\s*{% endif -%}', source)
    assert found


def test_a_signed_out_page_carries_the_beacon(app, redis, local):
    forget_login()
    html = app.test_client().get('/about').get_data(as_text=True)
    assert 'id="usage-beacon" data-url="/usage/script"' in html


def beacon_asked(app, path='/', method='GET', user=None, user_agent=CHROME, address='203.0.113.7', error=False):
    """usage_beacon for one request, as a page frame asks it, and whether the frame was noted as loading it."""
    with app.test_request_context(path, method=method, environ_base={'REMOTE_ADDR': address},
                                  headers={'User-Agent': user_agent}):
        if user is not None:
            login_user(user)
        else:
            logout_user()
        if error:
            usage_stats.mark_error_page()
        shown = usage_stats.usage_beacon()
        assert shown is usage_stats.is_visit()
        assert request.environ.get(usage_stats.BEACON_SHOWN, False) is shown
        return shown


def test_a_signed_out_get_for_a_page_is_a_visit_and_loads_the_beacon(app, redis):
    assert beacon_asked(app) is True


@pytest.mark.parametrize('kwargs', [{'method': 'POST'}, {'method': 'HEAD'}, {'path': '/health'}, {'path': '/health2'},
                                    {'path': '/anoobis?next=/c/news'}, {'path': '/honey/42'}, {'error': True},
                                    {'user_agent': 'Googlebot/2.1'}, {'address': ''}])
def test_what_is_not_a_visit_loads_no_beacon(app, redis, kwargs):
    """If the beacon ran on these pages, more addresses would "run the page's script" than are counted as visitors."""
    assert beacon_asked(app, **kwargs) is False


def test_a_member_loads_no_beacon(app, redis, local):
    user = make_user(local, 'reader', local=True)
    db.session.commit()
    assert beacon_asked(app, user=user) is False


def test_without_redis_no_page_loads_the_beacon(app, monkeypatch):
    monkeypatch.setattr(app_pkg, 'redis_client', None)
    assert beacon_asked(app) is False


def test_an_error_page_answered_200_is_not_counted(app, redis):
    with app.test_request_context('/', environ_base={'REMOTE_ADDR': '203.0.113.7'}, headers={'User-Agent': CHROME}):
        logout_user()
        usage_stats.mark_error_page()
        record_visit(page())
    assert redis.keys('usage:*') == []


def answered(app, status):
    """record_visit for a page whose frame loaded the beacon, answered `status`."""
    with app.test_request_context('/', environ_base={'REMOTE_ADDR': '203.0.113.7'}, headers={'User-Agent': CHROME}):
        logout_user()
        assert usage_stats.usage_beacon()
        record_visit(page(status=status))


@pytest.mark.parametrize('status', [404, 451, 500, 304])
def test_a_page_that_loaded_the_beacon_and_answered_other_than_200_warns(app, redis, status):
    """A view that sets an error status after rendering its frame must mark its page first: the suite fails on the
    warning, so no such view goes unnoticed."""
    with pytest.warns(usage_stats.BeaconOnErrorPage, match=rf'main.index answered {status} with the usage beacon'):
        answered(app, status)


def test_a_page_that_loaded_the_beacon_and_answered_200_is_counted_without_a_warning(app, redis):
    answered(app, 200)   # a warning would fail the test
    assert anonymous_usage_24h(utcnow()).visitors == 1


def test_real_error_pages_and_a_failed_sign_in_load_no_beacon(app, redis, local, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the sign-in page renders form.csrf_token
    forget_login()
    client = app.test_client()
    missing = client.get('/no-such-page-here', headers={'User-Agent': FIREFOX})   # the site's own 404 layout
    assert missing.status_code == 404 and '</html>' in missing.get_data(as_text=True)
    asset = client.get('/auth/no-such-page', headers={'User-Agent': FIREFOX})   # the bare 404 page
    assert asset.status_code == 404
    signin = client.post('/auth/login', data={}, headers={'User-Agent': FIREFOX})   # back with its errors
    assert signin.status_code == 200 and 'aria-invalid="true"' in signin.get_data(as_text=True)
    donations = client.get('/donations', headers={'User-Agent': FIREFOX})   # no plans offered: a 404
    assert donations.status_code == 404 and '</html>' in donations.get_data(as_text=True)
    for response in (missing, asset, signin, donations):
        assert 'usage-beacon' not in response.get_data(as_text=True)
    assert anonymous_usage_24h(utcnow()).visitors == 0


def test_a_cms_page_the_404_handler_serves_is_a_visit_and_loads_the_beacon(app, redis, local):
    db.session.add(CmsPage(url='/our-rules', title='Our rules', body='be kind', body_html='<p>be kind</p>'))
    db.session.commit()
    forget_login()
    response = app.test_client().get('/our-rules', headers={'User-Agent': FIREFOX})
    assert response.status_code == 200 and 'be kind' in response.get_data(as_text=True)
    assert 'id="usage-beacon"' in response.get_data(as_text=True)
    assert anonymous_usage_24h(utcnow()).visitors == 1


def test_a_cms_page_counts_as_the_cms_page_kind_not_none(app, redis, local):
    """A CMS page matches no route, so its request has no endpoint; the 404 handler that serves it names its kind."""
    db.session.add(CmsPage(url='/our-rules', title='Our rules', body='be kind', body_html='<p>be kind</p>'))
    db.session.commit()
    forget_login()
    client = app.test_client()
    assert client.get('/our-rules', headers={'User-Agent': FIREFOX}).status_code == 200
    assert client.get('/no/such/page', headers={'User-Agent': FIREFOX}).status_code == 404   # not a page view
    assert dict(anonymous_usage_24h(utcnow()).pages) == {CMS_PAGE: 1}


def test_a_members_only_cms_page_sends_fediverse_software_to_login_as_the_cms_page_kind(app, redis, local):
    db.session.add(CmsPage(url='/members', title='Members', body='hi', body_html='<p>hi</p>', members_only=True))
    db.session.commit()
    forget_login()
    response = app.test_client().get('/members', headers={'User-Agent': MASTODON, 'Accept': 'text/html'})
    assert response.status_code in REDIRECT_STATUSES
    assert anonymous_usage_24h(utcnow()).login_redirects == [('Mastodon (fediverse)', CMS_PAGE, 1)]


def test_users_seen_are_local_accounts_active_in_the_last_24_hours(app, local):
    remote = make_instance('remote.example')
    now = utcnow()
    seen = make_user(local, 'seen', local=True)
    seen.last_seen = now - timedelta(hours=23)
    unverified = make_user(local, 'unverified', local=True)
    unverified.verified = False
    unverified.last_seen = now - timedelta(minutes=1)
    stale = make_user(local, 'stale', local=True)
    stale.last_seen = now - timedelta(hours=25)
    banned = make_user(local, 'banned', local=True)
    banned.banned = True
    banned.last_seen = now
    deleted = make_user(local, 'deleted', local=True)
    deleted.deleted = True
    deleted.last_seen = now
    federated = make_user(remote, 'federated')
    federated.last_seen = now
    db.session.commit()
    assert users_seen_24h() == 2   # seen and unverified


@pytest.fixture
def admin_home(app, db_session, local):
    """A client signed in as an admin of a public instance."""
    db.session.get(Site, 1).private_instance = False
    admin = make_user(local, 'theadmin', local=True)
    db.session.commit()
    g.admin_ids = [admin.id]
    forget_login()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(admin.id)
        session['_fresh'] = True
    return client


def home(client, anonymous, users_seen=3, maintenance=None):
    """The admin home's HTML with the counts doubled."""
    with patch('app.admin.routes.anonymous_usage_24h', return_value=anonymous), \
            patch('app.admin.routes.users_seen_24h', return_value=users_seen), \
            patch('app.admin.routes.maintenance_page_24h', return_value=maintenance):
        return client.get('/admin/').get_data(as_text=True)


def _text(html, element_id):
    """The content of the paragraph with this id, or None."""
    found = re.search(rf'<p id="{element_id}"[^>]*>(.*?)</p>', html, re.S)
    return found.group(1) if found else None


def _rows(html):
    """The cells of each row of the table of browsers and apps."""
    table = re.search(r'<table [^>]*id="usage-agents">.*?</table>', html, re.S).group(0)
    return [tuple(re.findall(r'<td[^>]*>(.*?)</td>', row, re.S))
            for row in re.findall(r'<tr>\s*<td.*?</tr>', table, re.S)]


def test_the_admin_home_shows_the_counts_beside_resource_usage(admin_home):
    html = home(admin_home, AnonymousUsage(12, 7, 500, 40, 24, [AgentUsage('Chrome 131 / Windows', 10, 7, 30),
                                                               AgentUsage('curl', 2, 0, 10)]))
    assert _text(html, 'usage-users-seen') == 'Signed-in users seen: 3'
    assert _text(html, 'usage-anonymous') == 'Anonymous visitors (unique IP addresses, approximate): 12'
    assert _text(html, 'usage-ran-script') == \
        "Of these, ran the page's script (real browsers: people, or crawlers that drive one): 7"
    assert _text(html, 'usage-page-views') == 'Pages served to them: 40'
    assert _text(html, 'usage-turned-away') == 'Addresses sent to the bot challenge that never got a page (approximate): 500'
    assert _text(html, 'usage-hours') is None   # the whole window was recorded
    assert 'Anonymous visitors by browser or app (the 2 with the most pages)' in html
    assert 'Ran the script' in html
    assert _rows(html) == [('Chrome 131 / Windows', '10', '7', '30', '3.0', '-'), ('curl', '2', '0', '10', '5.0', '-')]
    assert html.index('Resource usage') < html.index('Usage in the last 24 hours') < html.index('Installed Plugins')


def test_the_admin_home_says_how_much_of_the_window_was_recorded(admin_home):
    html = home(admin_home, AnonymousUsage(1, 0, 0, 1, 3, [AgentUsage('Mozilla', 0, 0, 1)]))
    assert _text(html, 'usage-hours') == 'Recorded for 3 of the last 24 hours.'
    assert _text(html, 'usage-turned-away') is None   # no challenge turned anyone away: no line
    assert _rows(html) == [('Mozilla', '0', '0', '1', '-', '-')]   # an estimate of no addresses divides by nothing


def test_the_admin_home_lists_no_families_when_there_are_none(admin_home):
    html = home(admin_home, AnonymousUsage(0, 0, 0, 0, 0, []))
    assert _text(html, 'usage-anonymous') == 'Anonymous visitors (unique IP addresses, approximate): 0'
    assert 'usage-agents' not in html


def test_the_admin_home_says_when_the_anonymous_count_is_unavailable(admin_home):
    html = home(admin_home, None)
    assert _text(html, 'usage-anonymous') == 'Anonymous visitors (unique IP addresses): unavailable'
    assert _text(html, 'usage-page-views') is None and 'usage-agents' not in html
    assert _text(html, 'usage-ran-script') is None


def test_the_admin_home_counts_the_maintenance_pages_by_status(admin_home, app, monkeypatch):
    monkeypatch.setitem(app.config, 'MAINTENANCE_LOG', '/logs/maintenance.log')
    html = home(admin_home, None, maintenance=MaintenanceUsage(5, [(502, 3), (503, 2)]))
    none_served = home(admin_home, None, maintenance=MaintenanceUsage(0, []))
    unreadable = home(admin_home, None, maintenance=None)
    assert _text(html, 'usage-maintenance') == \
        'Maintenance page served (the site was down, restarting or in planned maintenance): 5 (502: 3, 503: 2)'
    assert _text(none_served, 'usage-maintenance') == \
        'Maintenance page served (the site was down, restarting or in planned maintenance): 0'
    assert _text(unreadable, 'usage-maintenance') == 'Maintenance page served: unavailable'


def test_the_admin_home_shows_the_maintenance_pages_by_request(admin_home, app, monkeypatch):
    monkeypatch.setitem(app.config, 'MAINTENANCE_LOG', '/logs/maintenance.log')
    html = home(admin_home, None, maintenance=MaintenanceUsage(9, [(502, 9)], [('POST', 'inbox', 6), ('GET', 'page', 1)]))
    all_recorded = home(admin_home, None, maintenance=MaintenanceUsage(2, [(502, 2)], [('POST', 'inbox', 2)]))
    none_recorded = home(admin_home, None, maintenance=MaintenanceUsage(2, [(502, 2)]))
    prefix = 'By request (method and kind; an inbox POST is a federation delivery, which its sender retries): '
    assert _text(html, 'usage-maintenance-requests') == prefix + 'POST inbox: 6, GET page: 1, not recorded: 2'
    assert _text(all_recorded, 'usage-maintenance-requests') == prefix + 'POST inbox: 2'
    assert _text(none_recorded, 'usage-maintenance-requests') is None


def test_the_admin_home_has_no_maintenance_line_without_a_log(admin_home, app, monkeypatch):
    monkeypatch.setitem(app.config, 'MAINTENANCE_LOG', '')
    assert _text(home(admin_home, None), 'usage-maintenance') is None


def _client_for(app, user):
    """A client signed in as `user`."""
    forget_login()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


def test_a_holder_of_change_instance_settings_sees_the_counts(app, admin_home, local):
    """Not only user 1: an instance-wide grant of the permission."""
    settings = make_user(local, 'settings', local=True)
    settings.verified = True
    db.session.commit()
    grant_permission(settings, 'change instance settings')
    html = home(_client_for(app, settings), AnonymousUsage(4, 1, 0, 4, 24, []), users_seen=2)
    assert _text(html, 'usage-users-seen') == 'Signed-in users seen: 2'
    assert _text(html, 'usage-anonymous') == 'Anonymous visitors (unique IP addresses, approximate): 4'


@pytest.mark.parametrize('give', ['staff', 'domain admin'])
def test_others_on_the_dashboard_get_no_counts_and_none_are_made(app, admin_home, local, give):
    """The counts are the whole instance's. Staff, and an admin whose grants reach only some domains, open the dashboard
    but neither see the counts nor cause them to be made.
    """
    holder = make_user(local, 'holder', local=True)
    holder.verified = True
    if give == 'staff':
        holder.roles.append(staff_role())
        db.session.commit()
    else:
        db.session.commit()
        role = grant_permission(holder, 'administer all users')
        hosted = SiteDomain(domain='hosted.example', scheme='https', federates=True)
        db.session.add(hosted)
        db.session.commit()
        limit_role(role, hosted)   # an admin of one hosted domain
    with patch('app.admin.routes.anonymous_usage_24h') as anonymous, \
            patch('app.admin.routes.users_seen_24h') as seen:
        response = _client_for(app, holder).get('/admin/')
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'Resource usage' in html
    assert 'Usage in the last 24 hours' not in html and 'usage-anonymous' not in html
    anonymous.assert_not_called()
    seen.assert_not_called()


def test_page_views_are_counted_by_kind_of_page(app, redis):
    visit(app, path='/')
    visit(app, path='/', address='203.0.113.8')
    visit(app, path='/communities')
    visit(app, path='/no/such/route')          # no endpoint
    usage = anonymous_usage_24h(NOW)
    assert usage.pages[0] == ('main.index', 2)
    assert dict(usage.pages) == {'main.index': 2, 'main.list_communities': 1, '(none)': 1}


def test_kinds_of_page_are_capped_an_hour(app, redis, monkeypatch):
    monkeypatch.setattr(usage_stats, 'PAGES_PER_HOUR', 1)
    visit(app, path='/')
    visit(app, path='/communities')
    visit(app, path='/')
    assert dict(anonymous_usage_24h(NOW).pages) == {'main.index': 2, 'Other': 1}


def test_at_most_pages_shown(app, redis, monkeypatch):
    monkeypatch.setattr(usage_stats, 'PAGES_SHOWN', 1)
    visit(app, path='/')
    visit(app, path='/communities')
    visit(app, path='/communities')
    assert anonymous_usage_24h(NOW).pages == [('main.list_communities', 2)]


def test_each_familys_kinds_of_page_are_counted(app, redis):
    """Which pages a family fetched: one page per address on the sign-in page reads differently from one on the home
    page."""
    visit(app, address='203.0.113.1', user_agent=CHROME, path='/auth/login')
    visit(app, address='203.0.113.2', user_agent=CHROME, path='/auth/login', when=NOW - timedelta(hours=3))
    visit(app, address='203.0.113.3', user_agent=CHROME, path='/')
    visit(app, address='198.51.100.9', user_agent=FIREFOX, path='/communities')
    agents = {row.agent: row.pages for row in anonymous_usage_24h(NOW).agents}
    assert agents == {'Chrome 131 / Windows': (('auth.login', 2), ('main.index', 1)),
                      'Firefox 133 / Linux': (('main.list_communities', 1),)}
    key = usage_stats.AGENT_PAGES_KEY.format(hour=HOUR, agent='Chrome 131 / Windows')
    assert redis.hgetall(key) == {'auth.login': '1', 'main.index': '1'}
    assert 0 < redis.ttl(key) <= TTL_SECONDS


def test_a_familys_kinds_of_page_keep_the_hours_caps(app, redis, monkeypatch):
    """A family past AGENTS_PER_HOUR and a kind past PAGES_PER_HOUR count under Other, as in the two tables they come
    from.
    """
    monkeypatch.setattr(usage_stats, 'AGENTS_PER_HOUR', 1)
    monkeypatch.setattr(usage_stats, 'PAGES_PER_HOUR', 1)
    visit(app, address='203.0.113.1', user_agent=CHROME, path='/')
    visit(app, address='203.0.113.2', user_agent=CHROME, path='/communities')
    visit(app, address='203.0.113.3', user_agent=FIREFOX, path='/')
    agents = {row.agent: row.pages for row in anonymous_usage_24h(NOW).agents}
    assert agents == {'Chrome 131 / Windows': (('Other', 1), ('main.index', 1)), OTHER: (('main.index', 1),)}


def agent_cells(html):
    """The last cell, the kinds of page, of each row of the table of browsers and apps."""
    table = re.search(r'<table [^>]*id="usage-agents">.*?</table>', html, re.S).group(0)
    return [re.findall(r'<td[^>]*>(.*?)</td>', row, re.S)[-1].strip()
            for row in re.findall(r'<tr>\s*<td.*?</tr>', table, re.S)]


def test_the_admin_home_lists_each_familys_kinds_of_page(admin_home):
    usage = AnonymousUsage(5, 1, 0, 5, 24, [
        AgentUsage('Chrome 156 / Windows', 9, 0, 9, (('auth.login', 8), ('main.about_page', 1))),
        AgentUsage('Go-http-client 1', 6, 0, 6, (('auth.login', 6),)),
        AgentUsage('Firefox 162 / Linux', 5, 3, 86)])   # recorded before kinds were kept by family
    html = home(admin_home, usage)
    assert '<th scope="col">Kinds of page</th>' in html
    several, one, none = agent_cells(html)
    assert re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', several)).strip() == \
        'auth.login 8 and 1 more auth.login 8 main.about_page 1'
    assert several.startswith('<details><summary><code>auth.login</code> 8 and 1 more</summary>')
    assert one == '<code>auth.login</code> 6'
    assert none == '-'


def test_the_admin_home_lists_the_kinds_of_page(admin_home):
    usage = AnonymousUsage(5, 1, 0, 5, 24, [], pages=[('main.index', 4), ('main.list_communities', 1)])
    html = home(admin_home, usage)
    table = re.search(r'<table [^>]*id="usage-pages">.*?</table>', html, re.S).group(0)
    assert re.findall(r'<code>([^<]*)</code></td>\s*<td class="text-end">(\d+)', table) == [
        ('main.index', '4'), ('main.list_communities', '1')]
    assert 'usage-pages' not in home(admin_home, AnonymousUsage(5, 1, 0, 5, 24, []))


def trap_hit(app, address='203.0.113.7', when=NOW):
    """record_trap_hit for one honeypot request from `address`."""
    with app.test_request_context('/honey/1', environ_base={'REMOTE_ADDR': address},
                                  headers={'User-Agent': CHROME}), patch('app.usage_stats.utcnow', return_value=when):
        usage_stats.record_trap_hit()


def test_a_signed_out_honeypot_page_is_not_a_visit(app, redis):
    """Crawlers that fetch one /honey URL per address would otherwise make up nearly all the visitors."""
    visit(app, path='/honey/42')
    visit(app, path='/honey')
    usage = anonymous_usage_24h(NOW)
    assert (usage.visitors, usage.page_views, usage.agents, usage.pages) == (0, 0, [], [])


def test_a_signed_in_honeypot_request_still_counts_as_signed_in(app, redis, local):
    user = make_user(local, 'curious', local=True)
    db.session.commit()
    visit(app, user=user, path='/honey')
    assert redis.pfcount(SIGNED_IN_KEY.format(hour=HOUR)) == 1


def test_honeypot_hits_are_counted_with_their_addresses(app, redis):
    trap_hit(app)
    trap_hit(app)
    trap_hit(app, address='203.0.113.8', when=NOW - timedelta(hours=5))
    trap_hit(app, address='203.0.113.9', when=NOW - timedelta(hours=25))   # outside the window
    trap_hit(app, address='')                                               # no address: nothing
    usage = anonymous_usage_24h(NOW)
    assert (usage.trap_hits, usage.trap_addresses, usage.visitors) == (3, 2, 0)
    for key in (usage_stats.TRAP_KEY.format(hour=HOUR), usage_stats.TRAP_HITS_KEY.format(hour=HOUR)):
        assert 0 < redis.ttl(key) <= TTL_SECONDS


def test_a_challenged_address_that_only_got_the_honeypot_was_turned_away(app, redis):
    visit(app, path='/anoobis?next=/c/news')
    visit(app, path='/honey/1')
    trap_hit(app)
    assert anonymous_usage_24h(NOW).turned_away == 1


def test_no_honeypot_hits_count_none(app, redis):
    usage = anonymous_usage_24h(NOW)
    assert (usage.trap_hits, usage.trap_addresses) == (0, 0)


def test_without_redis_a_honeypot_hit_records_nothing(app, monkeypatch, caplog):
    monkeypatch.setattr(app_pkg, 'redis_client', None)
    monkeypatch.setattr(usage_stats, 'address_digest', lambda *args: pytest.fail('counted without a Redis'))
    with caplog.at_level(logging.WARNING):
        trap_hit(app)   # no error
    assert caplog.records == []


def test_a_redis_failure_on_a_honeypot_hit_is_logged(app, monkeypatch, caplog):
    monkeypatch.setattr(app_pkg, 'redis_client', broken_redis())
    with caplog.at_level(logging.WARNING):
        trap_hit(app)
    assert 'usage stats: could not record a honeypot hit: down' in caplog.text


def test_the_admin_home_shows_honeypot_hits_on_their_own_line(admin_home):
    html = home(admin_home, AnonymousUsage(5, 1, 0, 5, 24, [], trap_hits=900, trap_addresses=850))
    assert _text(html, 'usage-trap') == \
        'Followed the hidden honeypot link (crawlers, not counted above): 900 requests from 850 addresses. Those also ' \
        'sent to the tarpit are the honeypot signal in the table below.'
    assert _text(home(admin_home, AnonymousUsage(5, 1, 0, 5, 24, [])), 'usage-trap') is None


FRIENDICA = "Friendica 'Interrupted Fern' 2024.12-1576; https://friendica.example"


def to_login(next_path='/u/someone/profile', status=302, location=None):
    """A redirect to the login page, or to `location`."""
    response = Response('', status=status)
    response.headers['Location'] = location or f'/auth/login?next={next_path}'
    return response


def test_a_fediverse_server_sent_to_the_login_page_is_counted_by_what_it_asked_for(app, redis):
    visit(app, path='/u/someone/profile', response=to_login(), user_agent=FRIENDICA)
    visit(app, path='/u/someone/profile', response=to_login(), user_agent=FRIENDICA, address='203.0.113.9')
    visit(app, path='/feed/list', response=to_login('/feed/list'), user_agent=MASTODON)
    usage = anonymous_usage_24h(NOW)
    assert usage.login_redirects == [('Friendica (fediverse)', 'user.edit_profile', 2),
                                     ('Mastodon (fediverse)', 'feed.feed_list', 1)]
    assert (usage.visitors, usage.page_views, usage.agents) == (0, 0, [])   # a redirect is not a page
    key = usage_stats.LOGIN_REDIRECTS_KEY.format(hour=HOUR)
    assert 0 < redis.ttl(key) <= TTL_SECONDS
    assert not any('203.0.113' in field or '?' in field for field in redis.hkeys(key))   # no address, no URL


@pytest.mark.parametrize('status', [301, 303, 307, 308])
def test_every_kind_of_redirect_to_the_login_page_counts(app, redis, status):
    visit(app, path='/feed/list', response=to_login(status=status), user_agent=FRIENDICA)
    assert anonymous_usage_24h(NOW).login_redirects == [('Friendica (fediverse)', 'feed.feed_list', 1)]


def test_a_head_and_an_absolute_location_count(app, redis):
    """Fediverse software often asks HEAD first, to see what a link is."""
    visit(app, path='/feed/list', method='HEAD', response=to_login(location='https://example.com/auth/login?next=/x'),
          user_agent=FRIENDICA)
    assert anonymous_usage_24h(NOW).login_redirects == [('Friendica (fediverse)', 'feed.feed_list', 1)]


def test_a_path_no_route_matches_counts_as_none(app, redis):
    visit(app, path='/no/such/route', response=to_login(), user_agent=FRIENDICA)
    assert anonymous_usage_24h(NOW).login_redirects == [('Friendica (fediverse)', NO_AGENT, 1)]


@pytest.mark.parametrize('kwargs', [
    {'user_agent': CHROME},                                                  # a browser: not a server
    {'user_agent': FRIENDICA, 'method': 'POST'},                             # not a fetch of a page
    {'user_agent': FRIENDICA, 'response': to_login(location='/c/news')},     # a redirect elsewhere
    {'user_agent': FRIENDICA, 'response': page()},                           # no redirect
])
def test_what_is_not_a_fediverse_server_sent_to_the_login_page_is_not_counted(app, redis, kwargs):
    visit(app, path='/feed/list', **{'response': to_login(), **kwargs})
    assert anonymous_usage_24h(NOW).login_redirects == []


def test_a_signed_in_request_sent_to_the_login_page_is_not_counted(app, redis, local):
    user = make_user(local, 'member', local=True)
    db.session.commit()
    visit(app, user=user, path='/feed/list', response=to_login(), user_agent=FRIENDICA)
    assert anonymous_usage_24h(NOW).login_redirects == []
    assert redis.pfcount(SIGNED_IN_KEY.format(hour=HOUR)) == 1


def test_endpoints_past_the_hours_limit_count_as_other(app, redis, monkeypatch):
    monkeypatch.setattr(usage_stats, 'LOGIN_REDIRECTS_PER_HOUR', 1)
    visit(app, path='/feed/list', response=to_login(), user_agent=FRIENDICA)
    visit(app, path='/feed/list', response=to_login(), user_agent=FRIENDICA)   # known: still its own
    visit(app, path='/u/someone/profile', response=to_login(), user_agent=FRIENDICA)
    visit(app, path='/u/someone/profile', response=to_login(), user_agent=FRIENDICA, when=NOW + timedelta(hours=1))
    assert anonymous_usage_24h(NOW + timedelta(hours=1)).login_redirects == [
        ('Friendica (fediverse)', 'feed.feed_list', 2), ('Friendica (fediverse)', OTHER, 1),
        ('Friendica (fediverse)', 'user.edit_profile', 1)]


def test_only_the_most_redirected_are_listed_and_only_from_the_window(app, redis, monkeypatch):
    monkeypatch.setattr(usage_stats, 'LOGIN_REDIRECTS_SHOWN', 1)
    visit(app, path='/feed/list', response=to_login(), user_agent=FRIENDICA)
    visit(app, path='/feed/list', response=to_login(), user_agent=FRIENDICA, when=NOW - timedelta(hours=23))
    visit(app, path='/u/a/profile', response=to_login(), user_agent=FRIENDICA, when=NOW - timedelta(hours=25))
    visit(app, path='/u/a/profile', response=to_login(), user_agent=FRIENDICA, when=NOW - timedelta(hours=26))
    visit(app, path='/u/a/profile', response=to_login(), user_agent=FRIENDICA, when=NOW - timedelta(hours=27))
    assert anonymous_usage_24h(NOW).login_redirects == [('Friendica (fediverse)', 'feed.feed_list', 2)]


def test_a_redis_failure_on_a_login_redirect_is_logged_and_the_response_goes_out(app, monkeypatch, caplog):
    monkeypatch.setattr(app_pkg, 'redis_client', broken_redis())
    with caplog.at_level(logging.WARNING):
        visit(app, path='/feed/list', response=to_login(), user_agent=FRIENDICA)
    assert 'usage stats: could not record a redirect to the login page: down' in caplog.text


def test_a_visit_keeps_the_login_redirects_warm(monkeypatch):
    redis = MagicMock()
    redis.pipeline.return_value.execute.return_value = [[] for _ in range(usage_stats.WINDOW_HOURS)]
    monkeypatch.setattr(usage_stats, '_last_warmed', None)
    keep_window_warm(redis, NOW)
    touched = redis.touch.call_args.args
    assert usage_stats.LOGIN_REDIRECTS_KEY.format(hour=HOUR) in touched
    assert usage_stats.LOGIN_REDIRECTS_KEY.format(hour=hour_bucket(NOW - timedelta(hours=23))) in touched


def test_the_hook_counts_a_real_fediverse_fetch_sent_to_the_login_page(app, redis):
    """A signed-in-only view, fetched by another server as a link preview would."""
    db.session.get(Site, 1).private_instance = False
    db.session.commit()
    forget_login()
    response = app.test_client().get('/feed/list', environ_base={'REMOTE_ADDR': '198.51.100.4'},
                                     headers={'User-Agent': FRIENDICA})
    assert response.status_code == 302 and '/auth/login' in response.location
    assert anonymous_usage_24h(utcnow()).login_redirects == [('Friendica (fediverse)', 'feed.feed_list', 1)]


def test_the_hook_counts_a_fetch_from_a_storefront_that_requires_login(app, redis):
    db.session.get(Site, 1).private_instance = True
    db.session.commit()
    forget_login()
    response = app.test_client().get('/', environ_base={'REMOTE_ADDR': '198.51.100.4'},
                                     headers={'User-Agent': MASTODON})
    assert response.status_code == 302 and '/auth/login' in response.location
    assert anonymous_usage_24h(utcnow()).login_redirects == [('Mastodon (fediverse)', 'main.index', 1)]


def test_the_admin_home_lists_fediverse_servers_sent_to_the_login_page(admin_home):
    usage = AnonymousUsage(5, 1, 0, 5, 24, [], login_redirects=[('Friendica (fediverse)', 'user.edit_profile', 10),
                                                                ('Mastodon (fediverse)', 'main.index', 2)])
    html = home(admin_home, usage)
    table = re.search(r'<table [^>]*id="usage-login-redirects">.*?</table>', html, re.S).group(0)
    assert 'Fediverse servers sent to the login page, by what they asked for (the 2 with the most).' in table
    assert re.findall(r'<td>([^<]*)</td>\s*<td><code>([^<]*)</code></td>\s*<td class="text-end">(\d+)', table) == [
        ('Friendica (fediverse)', 'user.edit_profile', '10'), ('Mastodon (fediverse)', 'main.index', '2')]
    assert 'usage-login-redirects' not in home(admin_home, AnonymousUsage(5, 1, 0, 5, 24, []))


EXAMPLE_BOT = 'Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; ExampleBot/2.1; +https://bot.example/bot.html) ' \
              'Chrome/131.0.0.0 Safari/537.36'


def solve(app, user_agent=EXAMPLE_BOT, address='203.0.113.7', when=NOW):
    """record_challenge_passed for one client."""
    with app.test_request_context('/anoobis/pass', environ_base={'REMOTE_ADDR': address},
                                  headers={'User-Agent': user_agent}), \
            patch('app.usage_stats.utcnow', return_value=when):
        usage_stats.record_challenge_passed()


@pytest.mark.parametrize('user_agent, expected', [
    (EXAMPLE_BOT, ('bot', 'ExampleBot')),
    ('Mozilla/5.0 (compatible; Example-Crawler; +https://example.com)', ('bot', 'Example-Crawler')),
    ('Mozilla/5.0 (compatible; Fetchling/1.0)', ('bot', 'Fetchling')),
    ('meta-externalagent/1.1 (+https://example.com/crawler)', ('bot', 'meta-externalagent')),
    ('examplespider', ('bot', 'examplespider')),
    (MASTODON, ('bot', 'Mastodon (fediverse)')),
    ('curl/8.5.0', ('bot', 'curl 8')),
    ('', ('bot', NO_AGENT)),
    # a browser's user agent with a link to its operator; the link's own words name nobody
    (CHROME + ' (+https://example.com/some-bot/)', ('bot', 'Chrome 131 / Windows')),
    (CHROME, ('browser', 'Chrome 131 / Windows')),
    (FIREFOX, ('browser', 'Firefox 133 / Linux')),
    # a phone whose model ends in "bot", and an old browser that says "compatible"
    ('Mozilla/5.0 (Linux; Android 13; CUBOT X30) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile '
     'Safari/537.36', ('browser', 'Chrome Mobile 131 / Android')),
    ('Mozilla/5.0 (compatible; MSIE 10.0; Windows NT 6.2)', ('browser', 'IE 10 / Windows')),
])
def test_who_solved_a_challenge_is_who_the_client_says_it_is(user_agent, expected):
    assert usage_stats.solver(user_agent) == expected


def test_a_very_long_user_agent_names_a_bot_of_bounded_length_quickly():
    started = usage_stats.time.monotonic()
    kind, name = usage_stats.solver('a' * 20000 + 'bot')
    assert (kind, len(name) <= 80) == ('bot', True)
    assert usage_stats.time.monotonic() - started < 2


def test_solved_challenges_are_counted_by_who_solved_them(app, redis):
    for address in ('203.0.113.7', '203.0.113.7', '203.0.113.8'):
        solve(app, address=address)
    solve(app, when=NOW - timedelta(hours=23))
    solve(app, when=NOW - timedelta(hours=24))   # out of the window
    solve(app, user_agent=CHROME, address='203.0.113.9')
    usage = anonymous_usage_24h(NOW)
    assert usage.solvers == [('bot', 'ExampleBot', 4, 2), ('browser', 'Chrome 131 / Windows', 1, 1)]
    assert usage.solves == {'bot': 4, 'browser': 1}
    assert usage.verdicts['event:passed'] == 5
    for key in redis.keys('usage:*solve*'):
        assert 0 < redis.ttl(key) <= TTL_SECONDS
    assert not any('203.0.113' in field for field in redis.hkeys(usage_stats.SOLVES_KEY.format(hour=HOUR)))


def test_a_solver_with_no_address_is_counted_without_one(app, redis):
    solve(app, address='')
    assert anonymous_usage_24h(NOW).solvers == [('bot', 'ExampleBot', 1, 0)]


def test_solvers_past_the_hours_limit_count_as_other_of_their_kind(app, redis, monkeypatch):
    monkeypatch.setattr(usage_stats, 'SOLVERS_PER_HOUR', 1)
    for user_agent in (EXAMPLE_BOT, EXAMPLE_BOT, 'curl/8.5.0', CHROME):
        solve(app, user_agent=user_agent)
    assert anonymous_usage_24h(NOW).solvers == [('bot', 'ExampleBot', 2, 1), ('bot', OTHER, 1, 1),
                                                ('browser', OTHER, 1, 1)]


def test_only_the_solvers_with_the_most_are_listed_and_the_totals_hold_them_all(app, redis, monkeypatch):
    monkeypatch.setattr(usage_stats, 'SOLVERS_SHOWN', 1)
    for user_agent in ('curl/8.5.0', EXAMPLE_BOT, EXAMPLE_BOT):
        solve(app, user_agent=user_agent)
    usage = anonymous_usage_24h(NOW)
    assert usage.solvers == [('bot', 'ExampleBot', 2, 1)]
    assert usage.solves == {'bot': 3}


def test_a_redis_failure_on_who_solved_a_challenge_is_logged(app, redis, monkeypatch, caplog):
    monkeypatch.setattr(usage_stats, '_record_verdict_fields', lambda *args: None)
    monkeypatch.setattr(app_pkg, 'redis_client', broken_redis())
    with caplog.at_level(logging.WARNING):
        solve(app)
    assert 'usage stats: could not record who solved a challenge: down' in caplog.text


def test_a_visit_keeps_the_solvers_warm(app, redis, monkeypatch):
    solve(app)
    monkeypatch.setattr(usage_stats, '_last_warmed', None)
    with patch.object(redis, 'touch') as touch:
        keep_window_warm(redis, NOW)
    touched = touch.call_args.args
    assert usage_stats.SOLVES_KEY.format(hour=HOUR) in touched
    assert usage_stats.SOLVER_KEY.format(hour=HOUR, solver='bot\tExampleBot') in touched


@pytest.mark.parametrize('template', ['admin/home.html', 'ui/modern/admin/home.html'])
def test_both_themes_list_who_solved_the_challenge(admin_home, monkeypatch, template):
    import app.admin.routes as admin_routes
    from flask import render_template
    monkeypatch.setattr(admin_routes, 'render_template', lambda _name, **kwargs: render_template(template, **kwargs))
    usage = AnonymousUsage(5, 1, 0, 5, 24, [], solves={'bot': 9, 'browser': 2}, solvers=[
        usage_stats.SolverUsage('bot', '<b>Bot', 7, 3), usage_stats.SolverUsage('browser', 'Chrome 131 / Windows', 2, 1)])
    table = re.search(r'<table [^>]*id="usage-solvers">.*?</table>', home(admin_home, usage), re.S).group(0)
    rows = [[re.sub(r'<[^>]+>', '', cell) for cell in re.findall(r'<td[^>]*>(.*?)</td>', row, re.S)]
            for row in re.findall(r'<tr>\s*<td.*?</tr>', table, re.S)]
    assert rows == [['Say they are bots or other software', '9', ''], ['&lt;b&gt;Bot', '7', '3'],
                    ['Say they are browsers', '2', ''], ['Chrome 131 / Windows', '2', '1']]
    assert 'usage-solvers' not in home(admin_home, AnonymousUsage(5, 1, 0, 5, 24, []))
