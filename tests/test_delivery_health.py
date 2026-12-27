"""The outbound delivery alert (spec 2026-12-10-outbound-delivery-alert-design.md).

Before: a peer refusing what we send left a row in the ActivityPub log (kept about two days) or, on the piefed_notifs
path, a warning in that service's own log, and nobody was told. Every Lemmy server refused everything we sent for
about 10 days unnoticed.
"""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import fakeredis
import httpx
import pytest

import app as app_pkg
import fastapi_server
from app import cli, db
from app.activitypub.signature import RequestNotSendable
from app.clock import utcnow
from app.constants import NOTIF_DEFAULT
from app.delivery_health import (ACCEPTED, ACTIVITIES_URL, BUSY, COUNTS_PREFIX, ERRORS_PREFIX, GONE, REFUSED,
                                 UNREACHABLE, check, drain, findings, prune, record_delivery, report, status_class,
                                 window_start)
from app.models import Notification
from app.tables.delivery import DeliveryAlert, DeliveryCount
from tests.factories import make_admin, make_instance, make_user
from tests.test_activitypub_signature import _Response, _deliver

pytestmark = pytest.mark.usefixtures('redis_double')

NOW = datetime(2026, 12, 10, 12, 30)
HOUR = NOW.replace(minute=0)


def counts(hour=None):
    return app_pkg.redis_client.hgetall(COUNTS_PREFIX + (hour or utcnow()).strftime('%Y%m%d%H'))


def answers(hour=None):
    return app_pkg.redis_client.hgetall(ERRORS_PREFIX + (hour or utcnow()).strftime('%Y%m%d%H'))


def stored(hour, host, status, count, last_error=None):
    db.session.add(DeliveryCount(hour=hour, host=host, status=status, count=count, last_error=last_error))
    db.session.commit()


@pytest.fixture
def admin(app, api_baseline):
    return make_admin(make_user(None, 'opsadmin', local=True))


@pytest.fixture
def mail(monkeypatch):
    sent = Mock()
    monkeypatch.setattr('app.delivery_health.send_email', sent)
    return sent


# --- status classes ---

@pytest.mark.parametrize('status, kind', [
    ('200', ACCEPTED), ('202', ACCEPTED), ('204', ACCEPTED), ('299', ACCEPTED),
    ('400', REFUSED), ('401', REFUSED), ('403', REFUSED), ('404', REFUSED), ('301', REFUSED), ('100', REFUSED),
    ('410', GONE), ('418', GONE), ('429', BUSY), ('500', BUSY), ('503', BUSY),
    ('timeout', UNREACHABLE), ('error', UNREACHABLE), (None, UNREACHABLE),
])
def test_status_class(status, kind):
    assert status_class(status) == kind


# --- counting on the Celery path ---

def test_a_count_and_the_refusal_are_kept_per_hour_host_and_status(app):
    record_delivery('https://Lemmy.Example/inbox', '400', 'Failed to parse object ' + 'x' * 400)
    record_delivery('https://lemmy.example/inbox', '400', 'second answer')
    record_delivery('https://lemmy.example/inbox', '200', 'ok body')

    assert counts() == {'lemmy.example 400': '2', 'lemmy.example 200': '1'}
    assert answers() == {'lemmy.example 400': 'second answer'}   # the last refusal; an accepted answer is not kept
    assert 0 < app_pkg.redis_client.ttl(COUNTS_PREFIX + utcnow().strftime('%Y%m%d%H')) <= 3 * 24 * 3600


def test_an_answer_is_cut_to_200_characters(app):
    record_delivery('https://lemmy.example/inbox', '400', 'x' * 400)

    assert answers() == {'lemmy.example 400': 'x' * 200}


def test_a_uri_without_a_host_counts_nothing(app):
    record_delivery('not a url', '400', 'x')

    assert counts() == {}


def test_counting_never_raises(app, monkeypatch):
    monkeypatch.setattr(app_pkg, 'redis_client', None)

    assert record_delivery('https://lemmy.example/inbox', '400', 'x') is None   # no exception


def test_counting_survives_a_redis_that_is_down(app, monkeypatch):
    """The failure is reached and swallowed, not avoided: the counter was asked for."""
    asked = []

    class Down:
        def pipeline(self, **kwargs):
            asked.append(kwargs)
            raise ConnectionError('redis down')
    monkeypatch.setattr(app_pkg, 'redis_client', Down())

    assert record_delivery('https://lemmy.example/inbox', '400', 'x') is None
    assert asked == [{'transaction': False}]


def test_post_request_counts_a_refusal_with_its_answer(app, db_session):
    _deliver(_Response(status_code=400, text='{"error":"Failed to parse object"}'))

    assert counts() == {'remote.example 400': '1'}
    assert answers() == {'remote.example 400': '{"error":"Failed to parse object"}'}


def test_post_request_counts_an_accepted_delivery(app, db_session):
    _deliver(_Response(status_code=202))

    assert counts() == {'remote.example 202': '1'}


@pytest.mark.parametrize('error, status', [(httpx.ReadTimeout('slow'), 'timeout'),
                                           (httpx.ConnectError('refused'), 'error'),
                                           (ValueError('bad uri'), 'error')])
def test_post_request_counts_a_delivery_with_no_answer(app, db_session, error, status):
    _deliver(raises=error)

    assert counts() == {f'remote.example {status}': '1'}


def test_post_request_does_not_count_what_it_refused_to_send(app, db_session):
    _deliver(raises=RequestNotSendable('refused'))

    assert counts() == {}


def test_post_request_does_not_count_a_delivery_never_attempted(app, db_session):
    _deliver(body={'type': 'Create'})   # no id: nothing a peer could accept

    assert counts() == {}


# --- counting on the piefed_notifs path ---

def test_the_notifs_service_writes_the_same_keys():
    from app import delivery_health
    assert fastapi_server.DELIVERY_COUNTS_PREFIX == delivery_health.COUNTS_PREFIX
    assert fastapi_server.DELIVERY_ERRORS_PREFIX == delivery_health.ERRORS_PREFIX
    assert fastapi_server.DELIVERY_HOUR_FORMAT == delivery_health.HOUR_FORMAT
    assert fastapi_server.DELIVERY_KEY_TTL_SECONDS == delivery_health.KEY_TTL_SECONDS
    assert fastapi_server.DELIVERY_ANSWER_LENGTH == delivery_health.ANSWER_LENGTH


@pytest.fixture
def notifs_redis(monkeypatch):
    server = fakeredis.FakeAsyncRedis(decode_responses=True)
    monkeypatch.setattr(fastapi_server, 'r', server)
    return server


def _notifs_counts(server):
    async def read():
        hour = utcnow().strftime('%Y%m%d%H')
        return (await server.hgetall(COUNTS_PREFIX + hour), await server.hgetall(ERRORS_PREFIX + hour))
    return asyncio.run(read())


def _send(monkeypatch, post):
    client = Mock()
    client.post = post
    monkeypatch.setattr(fastapi_server, 'http_client', client)
    return asyncio.run(fastapi_server.send_http_posts(['https://lemmy.example/inbox'], [{}], '{}'))


def test_the_notifs_service_counts_a_refusal(monkeypatch, notifs_redis):
    results = _send(monkeypatch, AsyncMock(return_value=httpx.Response(400, text='Failed to parse object')))

    assert results == [('https://lemmy.example/inbox', 400)]
    assert _notifs_counts(notifs_redis) == ({'lemmy.example 400': '1'}, {'lemmy.example 400': 'Failed to parse object'})


def test_the_notifs_service_counts_an_accepted_delivery_without_its_answer(monkeypatch, notifs_redis):
    _send(monkeypatch, AsyncMock(return_value=httpx.Response(200, text='fine')))

    assert _notifs_counts(notifs_redis) == ({'lemmy.example 200': '1'}, {})


def test_the_notifs_service_counts_a_timeout(monkeypatch, notifs_redis):
    """It named httpx.TimeoutError, which httpx does not have: every failed POST raised AttributeError instead."""
    results = _send(monkeypatch, AsyncMock(side_effect=httpx.ReadTimeout('slow')))

    assert results == [('https://lemmy.example/inbox', 'timeout')]
    assert _notifs_counts(notifs_redis) == ({'lemmy.example timeout': '1'}, {'lemmy.example timeout': 'timed out'})


def test_the_notifs_service_counts_a_transport_error(monkeypatch, notifs_redis):
    results = _send(monkeypatch, AsyncMock(side_effect=httpx.ConnectError('refused')))

    assert results == [('https://lemmy.example/inbox', 'error: refused')]
    assert _notifs_counts(notifs_redis) == ({'lemmy.example error': '1'}, {'lemmy.example error': 'refused'})


def test_the_notifs_service_counting_never_raises(monkeypatch):
    asked = []

    class Down:
        def pipeline(self, **kwargs):
            asked.append(kwargs)
            raise ConnectionError('redis down')
    monkeypatch.setattr(fastapi_server, 'r', Down())

    asyncio.run(fastapi_server.record_delivery('https://lemmy.example/inbox', '400', 'x'))   # no exception
    assert asked == [{'transaction': False}]   # reached the counter, and its failure was swallowed


def test_the_notifs_service_skips_a_url_without_a_host(notifs_redis):
    asyncio.run(fastapi_server.record_delivery('not a url', '400', 'x'))

    assert _notifs_counts(notifs_redis) == ({}, {})


# --- draining and pruning ---

def test_drain_moves_the_counters_into_the_table_and_adds_to_what_is_there(app, db_session):
    stored(HOUR, 'lemmy.example', '400', 5, 'older answer')
    redis = app_pkg.redis_client
    redis.hset(COUNTS_PREFIX + '2026121012', mapping={'lemmy.example 400': '3', 'masto.example 202': '7',
                                                       'nospace': '1', 'bad.example 400': 'x'})
    redis.hset(ERRORS_PREFIX + '2026121012', mapping={'lemmy.example 400': 'newest answer', 'nospace': 'x',
                                                       'only.example 403': 'an answer with no count'})
    redis.hset(COUNTS_PREFIX + 'not-an-hour', mapping={'a.example 200': '1'})

    assert drain() == 4

    rows = {(r.host, r.status): (r.count, r.last_error) for r in DeliveryCount.query.filter_by(hour=HOUR)}
    assert rows == {('lemmy.example', '400'): (8, 'newest answer'), ('masto.example', '202'): (7, None),
                    ('only.example', '403'): (0, 'an answer with no count'), ('bad.example', '400'): (0, None)}
    assert redis.exists(COUNTS_PREFIX + '2026121012', ERRORS_PREFIX + '2026121012') == 0
    assert redis.exists(COUNTS_PREFIX + 'not-an-hour') == 1   # not ours to take
    assert drain() == 0


def test_drain_keeps_a_stored_answer_when_no_new_one_came(app, db_session):
    stored(HOUR, 'lemmy.example', '400', 5, 'older answer')
    app_pkg.redis_client.hset(COUNTS_PREFIX + '2026121012', 'lemmy.example 400', '1')

    drain()

    assert db.session.get(DeliveryCount, (HOUR, 'lemmy.example', '400')).last_error == 'older answer'


def test_drain_leaves_a_key_another_drain_took_first(app, db_session, monkeypatch):
    redis = app_pkg.redis_client
    redis.hset(COUNTS_PREFIX + '2026121012', 'lemmy.example 400', '1')
    monkeypatch.setattr(redis, 'renamenx', lambda key, new: False)

    assert drain() == 0


def test_prune_deletes_counts_older_than_21_days(app, db_session):
    stored(NOW - timedelta(days=21, hours=1), 'old.example', '200', 1)
    stored(NOW - timedelta(days=20), 'recent.example', '200', 1)

    assert prune(NOW) == 1
    assert [r.host for r in DeliveryCount.query] == ['recent.example']


# --- the rules ---

def lemmy_hosts(n, software='lemmy'):
    return [make_instance(f'lemmy{i}.example', software=software).domain for i in range(n)]


def test_window_start_covers_this_hour_and_the_five_before():
    assert window_start(NOW) == datetime(2026, 12, 10, 7)


def test_a_software_refusing_half_of_at_least_20_answers_is_found(app, db_session):
    hosts = lemmy_hosts(2)
    stored(HOUR, hosts[0], '400', 10, 'Failed to parse object https://local.example/u/alice')
    stored(HOUR, hosts[1], '200', 10)
    stored(HOUR, hosts[1], '503', 50)        # busy and unreachable are not answers
    stored(HOUR, hosts[1], 'timeout', 50)

    found = findings(NOW)

    assert list(found) == ['software:lemmy']
    label, tally = found['software:lemmy']
    assert (label, tally.refused, tally.answered) == ('lemmy servers', 10, 20)


def test_a_software_just_under_either_threshold_is_not_found(app, db_session):
    hosts = lemmy_hosts(2)
    stored(HOUR, hosts[0], '400', 9)
    stored(HOUR, hosts[1], '200', 10)        # 9 of 19 answers
    make_instance('masto.example', software='mastodon')
    stored(HOUR, 'masto.example', '400', 9)
    stored(HOUR, 'masto.example', '200', 11)  # 9 of 20: under half

    assert findings(NOW) == {}


def test_counts_outside_the_window_are_not_read(app, db_session):
    hosts = lemmy_hosts(1)
    stored(window_start(NOW) - timedelta(hours=1), hosts[0], '400', 100)

    assert findings(NOW) == {}


def test_a_host_that_used_to_accept_and_now_refuses_everything_is_found(app, db_session):
    make_instance('pie.example', software='piefed')
    stored(window_start(NOW) - timedelta(days=2), 'pie.example', '202', 3)
    stored(HOUR, 'pie.example', '401', 10, 'Signature invalid')
    stored(HOUR, 'never.example', '400', 50)   # never accepted anything: a peer we cannot reach, not a change

    found = findings(NOW)

    assert list(found) == ['host:pie.example']
    assert found['host:pie.example'][0] == 'pie.example'


@pytest.mark.parametrize('refused, accepted, earlier_days', [(9, 0, 2), (10, 1, 2), (10, 0, 8)])
def test_a_host_short_of_the_rule_is_not_found(app, db_session, refused, accepted, earlier_days):
    stored(window_start(NOW) - timedelta(days=earlier_days), 'pie.example', '200', 3)
    stored(HOUR, 'pie.example', '401', refused)
    if accepted:
        stored(HOUR, 'pie.example', '200', accepted)

    assert findings(NOW) == {}


def test_hosts_of_a_software_already_found_are_not_listed_again(app, db_session):
    hosts = lemmy_hosts(1)
    stored(window_start(NOW) - timedelta(days=1), hosts[0], '200', 1)
    stored(HOUR, hosts[0], '400', 20)

    assert list(findings(NOW)) == ['software:lemmy']


def test_nothing_stored_finds_nothing(app, db_session):
    assert findings(NOW) == {}


# --- episodes and telling the admins ---

def lemmy_outage():
    hosts = lemmy_hosts(3)
    for host in hosts:
        stored(HOUR, host, '400', 10, f'Failed to parse object at {host}')
    stored(HOUR, hosts[0], '503', 2)
    return hosts


def test_an_outage_raises_one_alert_and_tells_each_admin(app, admin, mail, monkeypatch):
    monkeypatch.setitem(app.config, 'ERRORS_TO', 'ops@example.com, second@example.com')
    lemmy_outage()

    assert check(NOW) == (['software:lemmy'], [])

    alert = DeliveryAlert.query.one()
    assert (alert.scope, alert.opened_at, alert.closed_at) == ('software:lemmy', NOW, None)
    assert 'lemmy servers: 30 of 30 answers in the last 6 h were refusals (100%)' in alert.detail
    note = Notification.query.filter_by(user_id=admin.id).one()
    assert note.title == 'Outbound federation: lemmy servers refused 30 of 30 deliveries in 6 h'
    assert (note.url, note.notif_type, note.author_id) == (ACTIVITIES_URL, NOTIF_DEFAULT, admin.id)
    assert admin.unread_notifications == 1
    subject, sender, recipients, text_body, html_body = mail.call_args.args
    assert subject == note.title
    assert recipients == ['ops@example.com', 'second@example.com']
    assert 'Refusals by status: 400 x30' in text_body
    assert 'What they answered:' in text_body and 'Failed to parse object at lemmy0.example' in text_body
    assert 'Also: busy 2' in text_body
    assert 'flask resend-outage --help' in text_body
    assert html_body.startswith('<pre>')


def test_an_alert_is_raised_once_per_episode(app, admin, mail, monkeypatch):
    monkeypatch.setitem(app.config, 'ERRORS_TO', '')
    lemmy_outage()
    check(NOW)

    assert check(NOW + timedelta(minutes=15)) == ([], [])
    assert DeliveryAlert.query.count() == 1
    assert Notification.query.filter_by(user_id=admin.id).count() == 1
    mail.assert_not_called()   # no ERRORS_TO, no mail


def test_the_end_of_an_outage_closes_it_and_says_so(app, admin, mail, monkeypatch):
    monkeypatch.setitem(app.config, 'ERRORS_TO', 'ops@example.com')
    lemmy_outage()
    check(NOW)
    later = NOW + timedelta(hours=7)   # the outage's hour has left the window

    assert check(later) == ([], ['software:lemmy'])

    assert DeliveryAlert.query.one().closed_at == later
    titles = [n.title for n in Notification.query.filter_by(user_id=admin.id).order_by(Notification.id)]
    assert titles[-1] == 'Outbound federation: lemmy servers accept deliveries again'
    assert mail.call_args.args[0] == titles[-1]


def test_a_host_episode_is_named_by_its_host(app, admin, mail, monkeypatch):
    monkeypatch.setitem(app.config, 'ERRORS_TO', '')
    stored(window_start(NOW) - timedelta(days=1), 'pie.example', '200', 1)
    stored(HOUR, 'pie.example', '401', 10)
    check(NOW)

    assert check(NOW + timedelta(hours=7)) == ([], ['host:pie.example'])
    assert Notification.query.filter_by(user_id=admin.id).order_by(Notification.id.desc()).first().title == \
        'Outbound federation: pie.example accept deliveries again'


def test_several_new_scopes_share_one_alert(app, admin, mail, monkeypatch):
    monkeypatch.setitem(app.config, 'ERRORS_TO', '')
    lemmy_outage()
    stored(window_start(NOW) - timedelta(days=1), 'pie.example', '200', 1)
    stored(HOUR, 'pie.example', '401', 10)

    assert check(NOW) == (['host:pie.example', 'software:lemmy'], [])
    assert Notification.query.filter_by(user_id=admin.id).one().title == \
        'Outbound federation: pie.example refused 10 of 10 deliveries in 6 h (and 1 more)'


def test_a_long_title_is_cut_to_the_column(app, admin, mail, monkeypatch):
    from app import delivery_health
    monkeypatch.setattr(delivery_health, '_alert_title', lambda opened: 'x' * 200)
    lemmy_outage()

    check(NOW)

    assert Notification.query.filter_by(user_id=admin.id).one().title == 'x' * 149 + '…'


def test_check_drains_and_prunes_first(app, admin, mail, monkeypatch):
    monkeypatch.setitem(app.config, 'ERRORS_TO', '')
    lemmy_hosts(1)
    app_pkg.redis_client.hset(COUNTS_PREFIX + HOUR.strftime('%Y%m%d%H'), 'lemmy0.example 400', '25')
    stored(NOW - timedelta(days=30), 'old.example', '200', 1)

    assert check(NOW) == (['software:lemmy'], [])
    assert DeliveryCount.query.filter_by(host='old.example').count() == 0


def test_the_notifications_page_shows_the_alert(app, admin, mail, monkeypatch):
    monkeypatch.setitem(app.config, 'ERRORS_TO', '')
    lemmy_outage()
    check(NOW)
    admin.verified = True
    db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as session:
            session['_user_id'] = str(admin.id)
            session['_fresh'] = True
        page = client.get('/notifications').get_data(as_text=True)

    assert 'Outbound federation: lemmy servers refused 30 of 30 deliveries in 6 h' in page


# --- the report and the command ---

def test_the_report_lists_software_and_the_most_refused_hosts(app, db_session):
    lemmy_outage()
    make_instance('masto.example', software='mastodon')
    stored(HOUR, 'masto.example', '202', 40)

    text_ = report(NOW)

    assert text_.splitlines()[0] == 'Outbound deliveries since 2026-12-10 07:00 UTC'
    assert any(line.split() == ['lemmy', '0', '30', '2', '0', '0'] for line in text_.splitlines())
    assert any(line.split() == ['mastodon', '40', '0', '0', '0', '0'] for line in text_.splitlines())
    assert '  lemmy0.example: 10 of 10 (400 x10)' in text_


def test_the_report_with_no_refusals_has_no_host_list(app, db_session):
    assert 'Most refusals' not in report(NOW)


def test_the_command_reports_what_it_raised_and_ended(app, admin, mail, monkeypatch):
    monkeypatch.setitem(app.config, 'ERRORS_TO', '')
    cli.register(app)   # pyfedi.py registers the commands; the test app has none
    runner = app.test_cli_runner()
    with patch('app.delivery_health.check', return_value=(['software:lemmy'], ['host:pie.example'])), \
            patch('app.delivery_health.report', return_value='the report'):
        result = runner.invoke(args=['check-deliveries', '--report'])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == ['Alert raised: software:lemmy', 'Alert ended: host:pie.example',
                                          'the report']


def test_the_command_runs_the_real_check(app, admin, mail, monkeypatch):
    monkeypatch.setitem(app.config, 'ERRORS_TO', '')
    cli.register(app)
    result = app.test_cli_runner().invoke(args=['check-deliveries'])

    assert result.exit_code == 0, result.output
    assert result.output == ''
