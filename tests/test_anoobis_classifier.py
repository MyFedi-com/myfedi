"""The bot challenge's optional classifier (app/anoobis.py, docs/anoobis-classifier.md): a verdict per signed-out
request to a guarded page, the notes it is sent, the hidden link to the tarpit, and the counts."""
import json
import logging
import re
from unittest.mock import patch

import httpx
import pytest
import redis as redis_lib
import respx
from flask_login import login_user

import app as app_pkg
import app.anoobis as anoobis
from app import db
from app.usage_stats import VERDICT_CLASSES, VERDICTS_KEY, AnonymousUsage, anonymous_usage_24h, hour_bucket, \
    record_challenge_passed, record_verdict
from tests.conftest import forget_login
from tests.factories import make_instance, make_user
from tests.test_anoobis import DESKTOP, on  # noqa: F401 - the fixture
from tests.test_usage_stats import NOW, admin_home, home, local  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures('site')

BASE = 'http://classifier.test'
GOOGLEBOT = 'Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)'


@pytest.fixture(autouse=True)
def fresh_client(monkeypatch):
    monkeypatch.setattr(anoobis, '_client', None)
    monkeypatch.setattr(anoobis, '_last_logged', None)
    monkeypatch.setattr(anoobis, '_robots', {})


@pytest.fixture
def classifier(on, monkeypatch):   # noqa: F811 - pytest fixture
    monkeypatch.setitem(on.config, 'ANOOBIS_CLASSIFIER_URL', BASE + '/')
    monkeypatch.setitem(on.config, 'ANOOBIS_CLASSIFIER_TOKEN', 'secret-token')
    monkeypatch.setitem(on.config, 'ANOOBIS_TARPIT_URL', '/maze/')
    with respx.mock(base_url=BASE, assert_all_called=False) as router:
        router.post('/v1/ancient').respond(json={'ancient': False})   # the open pages ask it; a test may answer otherwise
        yield router


@pytest.fixture
def redis(app):
    client = app_pkg.redis_client
    if client is None:   # pragma: no cover - the suite always runs with Redis
        pytest.skip('no Redis')
    stale = client.keys('usage:*')
    if stale:
        client.delete(*stale)
    yield client
    stale = client.keys('usage:*')
    if stale:
        client.delete(*stale)


def answer(router, cls, signals=(), action='verdict'):
    return router.post(f'/v1/{action}').respond(json={'class': cls, 'signals': list(signals)})


def context(app, user_agent=DESKTOP, headers=None, address='203.0.113.7'):
    return app.test_request_context('/modlog', headers={'User-Agent': user_agent, **(headers or {})},
                                    environ_base={'REMOTE_ADDR': address})


# --- the decision ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('cls, tarpit, outcome', [
    (anoobis.LEGIT, '/maze/', anoobis.PAGE), (anoobis.HUMAN, '/maze/', anoobis.CHALLENGE),
    (anoobis.MALICIOUS, '/maze/', anoobis.TARPIT), (anoobis.MALICIOUS, '', anoobis.CHALLENGE),
])
def test_the_verdict_decides(classifier, on, monkeypatch, cls, tarpit, outcome):  # noqa: F811
    monkeypatch.setitem(on.config, 'ANOOBIS_TARPIT_URL', tarpit)
    answer(classifier, cls, ['listed'])
    with context(on), patch('app.usage_stats.record_verdict') as recorded:
        assert anoobis.decision() == outcome
    recorded.assert_called_once_with(anoobis.Verdict(cls, ('listed',)))


def test_the_classifier_replaces_the_allowlist(classifier, on):  # noqa: F811
    """A Googlebot user agent is no longer enough: the classifier said it came from elsewhere."""
    answer(classifier, anoobis.MALICIOUS, ['forged-crawler'])
    with context(on, GOOGLEBOT):
        assert anoobis.decision() == anoobis.TARPIT


def test_what_it_is_sent(classifier, on):  # noqa: F811
    route = answer(classifier, anoobis.HUMAN)
    with context(on, headers={'Sec-Fetch-Mode': 'navigate', 'Sec-CH-UA': '"Chromium";v="153"',
                              'Accept-Language': 'en'}), \
            patch('app.anoobis.cookie_secure', return_value=True):
        anoobis.decision()
    sent = route.calls.last.request
    assert sent.headers['Authorization'] == 'Bearer secret-token'
    assert json.loads(sent.content) == {'address': '203.0.113.7', 'user_agent': DESKTOP, 'sec_fetch_mode': 'navigate',
                                        'sec_ch_ua': '"Chromium";v="153"', 'accept_language': 'en', 'secure': True,
                                        'sec_fetch_site': '', 'sec_fetch_dest': '', 'sec_ch_ua_platform': '',
                                        'sec_ch_ua_mobile': '', 'accept': '', 'accept_encoding': '',
                                        'disallowed': True,   # robots.txt disallows /modlog
                                        'sign_in': False}


def test_the_consistency_headers_are_sent(classifier, on):  # noqa: F811
    route = answer(classifier, anoobis.HUMAN)
    headers = {'Sec-Fetch-Site': 'none', 'Sec-Fetch-Dest': 'document', 'Sec-CH-UA-Platform': '"Windows"',
               'Sec-CH-UA-Mobile': '?0', 'Accept': 'text/html', 'Accept-Encoding': 'gzip, br'}
    with context(on, headers=headers):
        anoobis.decision()
    sent = json.loads(route.calls.last.request.content)
    assert {field: sent[field] for field in ('sec_fetch_site', 'sec_fetch_dest', 'sec_ch_ua_platform',
                                             'sec_ch_ua_mobile', 'accept', 'accept_encoding')} == {
        'sec_fetch_site': 'none', 'sec_fetch_dest': 'document', 'sec_ch_ua_platform': '"Windows"',
        'sec_ch_ua_mobile': '?0', 'accept': 'text/html', 'accept_encoding': 'gzip, br'}


def test_long_values_are_cut(classifier, on):  # noqa: F811
    route = answer(classifier, anoobis.HUMAN)
    with context(on, 'x' * 5000, headers={'Accept': 'a' * 5000}):
        anoobis.decision()
    sent = json.loads(route.calls.last.request.content)
    assert (len(sent['user_agent']), len(sent['accept'])) == (anoobis.MAX_USER_AGENT, anoobis.MAX_HEADER)


@pytest.mark.parametrize('respond', [
    lambda route: route.mock(side_effect=httpx.ConnectError('down')),
    lambda route: route.mock(side_effect=httpx.ReadTimeout('slow')),
    lambda route: route.respond(500, json={'error': 'internal'}),
    lambda route: route.respond(200, text='not json'),
    lambda route: route.respond(200, json=['a list']),
    lambda route: route.respond(200, json={'class': 'likely-alien', 'signals': []}),
    lambda route: route.respond(200, json={'class': 'likely-human', 'signals': 'listed'}),
])
def test_any_failure_falls_back_to_the_allowlist(classifier, on, respond):  # noqa: F811
    respond(classifier.post('/v1/verdict'))
    with context(on, GOOGLEBOT), patch('app.usage_stats.record_verdict') as recorded:
        assert anoobis.decision() == anoobis.PAGE
    with context(on):
        assert anoobis.decision() == anoobis.CHALLENGE
    recorded.assert_not_called()


def test_failures_are_logged_at_most_once_a_minute(classifier, on):  # noqa: F811
    classifier.post('/v1/verdict').respond(503)
    with context(on), patch.object(on.logger, 'warning') as warning:
        with patch.object(anoobis, '_now', return_value=1000):
            anoobis.decision()
            anoobis.decision()
        with patch.object(anoobis, '_now', return_value=1000 + anoobis.LOG_EVERY_SECONDS):
            anoobis.decision()
    assert [call.args[0] for call in warning.call_args_list] == ['anoobis classifier /v1/verdict: status 503'] * 2


def test_signals_are_filtered_and_capped(classifier, on):  # noqa: F811
    answer(classifier, anoobis.HUMAN, ['ok-signal', 'Bad Signal', 7, 'x' * 41] + [f'more-{c}' for c in 'abcdefghij'])
    with context(on):
        verdict = anoobis.classifier_verdict()
    assert verdict.signals[0] == 'ok-signal' and len(verdict.signals) == anoobis.MAX_SIGNALS
    assert all(re.fullmatch(r'[a-z][a-z-]*', signal) for signal in verdict.signals)


def test_members_onion_visitors_and_passes_never_reach_it(classifier, on):  # noqa: F811
    route = answer(classifier, anoobis.MALICIOUS)
    user = make_user(make_instance('test.piefed.local'), 'reader', local=True)
    db.session.commit()
    with context(on):
        login_user(user)
        assert anoobis.decision() == anoobis.PAGE
    with context(on), patch('app.anoobis.is_onion_request', return_value=True):
        assert anoobis.decision() == anoobis.PAGE
    with context(on), patch('app.anoobis.passed', return_value=True):
        assert anoobis.decision() == anoobis.PAGE
    assert not route.called


def test_without_a_classifier_nothing_is_asked(on):  # noqa: F811
    with respx.mock(assert_all_called=False) as router, context(on):
        assert anoobis.ask_classifier('verdict') is None
        anoobis.note_challenged()
        with patch('app.usage_stats.record_challenge_passed') as recorded:
            anoobis.note_passed()
        assert not router.calls and not recorded.called


def test_the_http_client_is_made_once(classifier, on):  # noqa: F811
    with context(on):
        assert anoobis._http() is anoobis._http()


@pytest.mark.parametrize('respond, trapped', [
    (lambda route: route.respond(json={'listed': True}), True),
    (lambda route: route.respond(json={'listed': False}), False),
    (lambda route: route.mock(side_effect=httpx.ConnectError('down')), True),
])
def test_note_trap(classifier, on, respond, trapped):  # noqa: F811
    respond(classifier.post('/v1/trap'))
    with context(on):
        assert anoobis.note_trap() is trapped


# --- the routes ---------------------------------------------------------------------------------------------------------

def test_a_guarded_page_redirects_a_malicious_client_to_the_tarpit(classifier, on):  # noqa: F811
    answer(classifier, anoobis.MALICIOUS, ['listed'])
    response = on.test_client().get('/modlog', headers={'User-Agent': DESKTOP})
    assert response.status_code == 302 and response.headers['Location'] == '/maze/'


def test_the_challenge_page_notes_itself_and_carries_the_hidden_link(classifier, on):  # noqa: F811
    challenged = classifier.post('/v1/challenged').respond(json={'listed': False})
    html = on.test_client().get('/anoobis?next=/modlog', headers={'User-Agent': DESKTOP}).get_data(as_text=True)
    assert challenged.call_count == 1
    link = re.search(r'<a href="(/anoobis/more\?t=[^"]+)" hidden aria-hidden="true" tabindex="-1">', html)
    assert link


def test_no_hidden_link_without_a_tarpit(classifier, on, monkeypatch):  # noqa: F811
    monkeypatch.setitem(on.config, 'ANOOBIS_TARPIT_URL', '')
    classifier.post('/v1/challenged').respond(json={'listed': False})
    html = on.test_client().get('/anoobis?next=/modlog').get_data(as_text=True)
    assert '/anoobis/more' not in html


def test_a_member_on_the_challenge_page_is_not_noted(classifier, on):  # noqa: F811
    challenged = classifier.post('/v1/challenged').respond(json={'listed': False})
    user = make_user(make_instance('test.piefed.local'), 'reader', local=True)
    db.session.commit()
    forget_login()
    client = on.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    assert client.get('/anoobis?next=/modlog').status_code == 200
    assert not challenged.called


def test_a_solved_challenge_is_noted(classifier, on, monkeypatch):  # noqa: F811
    passed = classifier.post('/v1/passed').respond(json={})
    monkeypatch.setitem(on.config, 'ANOOBIS_DIFFICULTY_DESKTOP', 0)
    with on.test_request_context('/'):
        token = anoobis._serializer(anoobis.CHALLENGE_SALT).dumps({'salt': 'x', 'bits': 0})
    with patch('app.usage_stats.record_challenge_passed') as recorded:
        response = on.test_client().get('/anoobis/pass', query_string={'token': token, 'nonce': '0', 'next': '/'})
    assert response.status_code == 302 and passed.call_count == 1 and recorded.call_count == 1


def trap_link(app, user_agent=DESKTOP, address='127.0.0.1'):
    with app.test_request_context('/', headers={'User-Agent': user_agent}, environ_base={'REMOTE_ADDR': address}):
        return f'/anoobis/more?t={anoobis.trap_token()}'


def test_the_hidden_link_sends_a_crawler_to_the_tarpit_and_counts_it(classifier, on, redis):  # noqa: F811
    classifier.post('/v1/trap').respond(json={'listed': True})
    response = on.test_client().get(trap_link(on), headers={'User-Agent': DESKTOP})
    assert response.status_code == 302 and response.headers['Location'] == '/maze/'
    counts = redis.hgetall(VERDICTS_KEY.format(hour=hour_bucket(anoobis_now())))
    assert {(k.decode() if isinstance(k, bytes) else k): int(v) for k, v in counts.items()} == {'class:likely-malicious': 1, 'signal:likely-malicious:trap': 1}


def anoobis_now():
    from app.usage_stats import utcnow
    return utcnow()


def test_the_hidden_link_spares_a_verified_crawler(classifier, on):  # noqa: F811
    classifier.post('/v1/trap').respond(json={'listed': False})
    assert on.test_client().get(trap_link(on, GOOGLEBOT), headers={'User-Agent': GOOGLEBOT}).status_code == 404


def test_a_copied_link_traps_nobody_else(classifier, on):  # noqa: F811
    """Security review 2026-12-06: the link posted to the fediverse must not list the servers fetching its preview."""
    trap = classifier.post('/v1/trap').respond(json={'listed': True})
    client = on.test_client()
    mastodon = 'http.rb/5.2.0 (Mastodon/4.3.2; +https://mastodon.example/)'
    assert client.get(trap_link(on), headers={'User-Agent': mastodon}).status_code == 404       # another agent
    assert client.get(trap_link(on, address='198.51.100.1'), headers={'User-Agent': DESKTOP}).status_code == 404
    assert client.get('/anoobis/more?t=forged', headers={'User-Agent': DESKTOP}).status_code == 404
    assert client.get('/anoobis/more', headers={'User-Agent': DESKTOP}).status_code == 404
    with patch.object(anoobis, '_now', return_value=1_000_000):
        stale = trap_link(on)
    with patch.object(anoobis, '_now', return_value=1_000_000 + anoobis.CHALLENGE_MAX_AGE + 1):
        assert client.get(stale, headers={'User-Agent': DESKTOP}).status_code == 404
    assert not trap.called


def test_the_hidden_link_sends_members_and_pass_holders_home(classifier, on):  # noqa: F811
    trap = classifier.post('/v1/trap').respond(json={'listed': True})
    client = on.test_client()
    with on.test_request_context('/'):
        token = anoobis.pass_token()
    client.set_cookie(anoobis.COOKIE, token, domain=on.config['SERVER_NAME'])
    response = client.get('/anoobis/more')
    assert response.status_code == 302 and response.headers['Location'] == '/'
    user = make_user(make_instance('test.piefed.local'), 'reader', local=True)
    db.session.commit()
    forget_login()
    member = on.test_client()
    with member.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    assert member.get('/anoobis/more').headers['Location'] == '/'
    assert not trap.called


@pytest.mark.parametrize('url, tarpit', [('', '/maze/'), (BASE, '')])
def test_the_hidden_link_is_a_404_unless_both_are_set(on, monkeypatch, url, tarpit):  # noqa: F811
    monkeypatch.setitem(on.config, 'ANOOBIS_CLASSIFIER_URL', url)
    monkeypatch.setitem(on.config, 'ANOOBIS_TARPIT_URL', tarpit)
    assert on.test_client().get('/anoobis/more').status_code == 404


def test_robots_disallows_the_challenge_and_the_tarpit(on, monkeypatch):  # noqa: F811
    monkeypatch.setitem(on.config, 'ANOOBIS_TARPIT_URL', '/maze/')
    text = on.test_client().get('/robots.txt').get_data(as_text=True)
    assert '\nDisallow: /anoobis\nDisallow: /maze/\n' in text
    monkeypatch.setitem(on.config, 'ANOOBIS_TARPIT_URL', '')
    text = on.test_client().get('/robots.txt').get_data(as_text=True)
    assert '\nDisallow: /anoobis\n' in text and '/maze/' not in text


# --- the counts ---------------------------------------------------------------------------------------------------------

def verdict(app, cls, signals=(), address='203.0.113.7'):
    with app.test_request_context('/', environ_base={'REMOTE_ADDR': address}), \
            patch('app.usage_stats.utcnow', return_value=NOW):
        record_verdict(anoobis.Verdict(cls, tuple(signals)))


def test_verdicts_are_counted_per_class_and_signal(app, redis):
    verdict(app, anoobis.MALICIOUS, ['listed'])
    verdict(app, anoobis.MALICIOUS, ['listed'], address='203.0.113.8')
    verdict(app, anoobis.HUMAN, ['stale-browser'])
    verdict(app, anoobis.HUMAN, address='')   # no address (an onion): counted, no address
    verdict(app, 'likely-alien')               # not a class: ignored
    usage = anonymous_usage_24h(NOW)
    assert usage.verdicts == {'class:likely-human': 2, 'class:likely-malicious': 2,
                              'signal:likely-malicious:listed': 2, 'signal:likely-human:stale-browser': 1}
    assert list(usage.verdicts) == ['class:likely-human', 'signal:likely-human:stale-browser',
                                    'class:likely-malicious', 'signal:likely-malicious:listed']   # signals under class
    assert usage.verdict_addresses == {'likely-human': 1, 'likely-malicious': 2}


def test_a_signal_is_counted_under_each_class_it_came_with(app, redis):
    """The same signal behind two classes is two rows, each under its own class: one list of signals sorted by
    count across every class read as if it belonged to whichever class came above it."""
    verdict(app, anoobis.MALICIOUS, ['ancient-browser', 'stale-browser'])
    verdict(app, anoobis.MALICIOUS, ['ancient-browser'])
    verdict(app, anoobis.HUMAN, ['stale-browser'])
    verdict(app, anoobis.HUMAN, ['stale-browser'])
    verdict(app, anoobis.HUMAN, ['no-accept-language'])
    usage = anonymous_usage_24h(NOW)
    assert list(usage.verdicts.items()) == [
        ('class:likely-human', 3), ('signal:likely-human:stale-browser', 2),
        ('signal:likely-human:no-accept-language', 1),
        ('class:likely-malicious', 2), ('signal:likely-malicious:ancient-browser', 2),
        ('signal:likely-malicious:stale-browser', 1)]


def test_signals_recorded_without_their_class_come_last(app, redis):
    """Hours recorded before signals carried their class ("signal:<name>") stay in the window for a day."""
    verdict(app, anoobis.HUMAN, ['listed'])
    app_pkg.redis_client.hincrby(VERDICTS_KEY.format(hour=hour_bucket(NOW)), 'signal:stale-browser', 50)
    usage = anonymous_usage_24h(NOW)
    assert list(usage.verdicts.items()) == [('class:likely-human', 1), ('signal:likely-human:listed', 1),
                                            ('signal:stale-browser', 50)]


def passed(app, address='203.0.113.7'):
    with app.test_request_context('/', environ_base={'REMOTE_ADDR': address}), \
            patch('app.usage_stats.utcnow', return_value=NOW):
        record_challenge_passed()


def test_solved_challenges_are_counted_beside_the_classes(app, redis):
    verdict(app, anoobis.HUMAN)
    verdict(app, anoobis.HUMAN, address='203.0.113.8')
    passed(app)
    passed(app)
    usage = anonymous_usage_24h(NOW)
    assert usage.verdicts == {'class:likely-human': 2, 'event:passed': 2}
    assert usage.verdict_addresses == {'likely-human': 2, 'passed': 1}


def test_a_redis_failure_on_a_solved_challenge_is_logged(app, redis):
    with patch.object(app_pkg.redis_client, 'hlen', side_effect=redis_lib.RedisError('gone')), \
            patch.object(app.logger, 'warning') as warning:
        passed(app)
    assert 'could not record a solved challenge' in warning.call_args.args[0]


def test_the_names_an_hour_are_capped(app, redis, monkeypatch):
    monkeypatch.setattr('app.usage_stats.VERDICT_FIELDS_PER_HOUR', 3)
    verdict(app, anoobis.HUMAN, ['a', 'b', 'c'])   # takes three names
    verdict(app, anoobis.HUMAN, ['d'])             # one more is allowed: the class
    counts = anonymous_usage_24h(NOW).verdicts
    assert counts == {'class:likely-human': 2, 'signal:likely-human:a': 1, 'signal:likely-human:b': 1}


def test_a_redis_failure_is_logged(app, redis):
    with patch.object(app_pkg.redis_client, 'hlen', side_effect=redis_lib.RedisError('gone')), \
            patch.object(app.logger, 'warning') as warning:
        verdict(app, anoobis.HUMAN)
    assert 'could not record a verdict' in warning.call_args.args[0]


def test_without_redis_nothing_is_counted(app, monkeypatch, caplog):
    """Returned before anything is computed or logged: a Redis that fails is logged (above); none is not a failure."""
    monkeypatch.setattr(app_pkg, 'redis_client', None)
    monkeypatch.setattr('app.usage_stats.hour_bucket', lambda *args: pytest.fail('counted without a Redis'))
    with caplog.at_level(logging.WARNING):
        verdict(app, anoobis.HUMAN)
        passed(app)
    assert caplog.records == []


def test_the_classes_match():
    assert VERDICT_CLASSES == anoobis.CLASSES


def test_the_admin_home_lists_the_verdicts(admin_home):  # noqa: F811
    usage = AnonymousUsage(5, 1, 0, 5, 24, [], {'class:likely-human': 20, 'class:likely-malicious': 9,
                                                'signal:likely-malicious:listed': 7,
                                                'signal:likely-malicious:honeypot': 2,
                                                'signal:likely-malicious:trap': 1,
                                                'event:passed': 3, 'class:likely-legitimate-bot': 2,
                                                'class:likely-alien': 1},
                           {'likely-human': 18, 'likely-malicious': 4, 'passed': 2})
    html = home(admin_home, usage)
    table = re.search(r'<table [^>]*id="usage-verdicts">.*?</table>', html, re.S).group(0)
    rows = [tuple(re.sub(r'<[^>]+>', '', cell).strip() for cell in re.findall(r'<td[^>]*>(.*?)</td>', row, re.S))
            for row in re.findall(r'<tr>\s*<td.*?</tr>', table, re.S)]
    assert rows == [('Not identified: sent to the challenge likely-human', '20', '18'),
                    ('Likely malicious: sent to the tarpit likely-malicious', '9', '4'), ('listed', '7', ''),
                    ('followed the honeypot link honeypot', '2', ''),
                    ("followed the challenge page's hidden link trap", '1', ''),
                    ('Solved the challenge (real browsers: people, or crawlers that drive one) passed', '3', '2'),
                    ('Identified bot: served the page likely-legitimate-bot', '2', '0'), ('likely-alien', '1', '0')]
    assert '<code>likely-human</code>' in table
    assert 'One request can carry several signals' in table
    assert '<span class="ps-3">listed</span>' in table   # a signal is set in under its class


def test_signals_recorded_without_their_class_come_under_a_heading_of_their_own(admin_home):  # noqa: F811
    """Signals counted before they carried their class ("signal:<name>") come last (_verdicts). Set in under no
    heading, they read as the last class's: 393 "ancient-browser" under 55 solved challenges."""
    usage = AnonymousUsage(5, 1, 0, 5, 24, [], {'class:likely-human': 20, 'signal:likely-human:stale-browser': 4,
                                                'event:passed': 3, 'signal:ancient-browser': 393,
                                                'signal:stale-browser': 270},
                           {'likely-human': 18, 'passed': 2})
    html = home(admin_home, usage)
    table = re.search(r'<table [^>]*id="usage-verdicts">.*?</table>', html, re.S).group(0)
    rows = [tuple(re.sub(r'<[^>]+>', '', cell).strip() for cell in re.findall(r'<td[^>]*>(.*?)</td>', row, re.S))
            for row in re.findall(r'<tr>\s*<td.*?</tr>', table, re.S)]
    assert rows == [('Not identified: sent to the challenge likely-human', '20', '18'), ('stale-browser', '4', ''),
                    ('Solved the challenge (real browsers: people, or crawlers that drive one) passed', '3', '2'),
                    ('Signals recorded before they were kept under their class, of any class', '', ''),
                    ('ancient-browser', '393', ''), ('stale-browser', '270', '')]


def test_without_classless_signals_there_is_no_heading_for_them(admin_home):  # noqa: F811
    usage = AnonymousUsage(5, 1, 0, 5, 24, [], {'class:likely-human': 20, 'signal:likely-human:stale-browser': 4},
                           {'likely-human': 18})
    assert 'before they were kept under their class' not in home(admin_home, usage)


def test_the_admin_home_has_no_verdict_table_without_verdicts(admin_home):  # noqa: F811
    assert 'usage-verdicts' not in home(admin_home, AnonymousUsage(5, 1, 0, 5, 24, []))


# --- robots.txt ----------------------------------------------------------------------------------------------------------

ROBOTS = """Sitemap: https://example.com/sitemap.xml
User-Agent: *
  Disallow: /u/
  Disallow: /post/*/options
  Disallow: /exact$
  Allow: /u/public
  Disallow:
  Content-Signal: ai-train=no

User-agent: GPTBot
Disallow: /

User-Agent: ImagesiftBot
Crawl-delay: 5

User-Agent: VelenPublicWebCrawler
Disallow: /

User-agent: Baiduspider
User-agent: PetalBot
Disallow: / # everything
Allow: /about

no field here
License: https://example.com/rsl.xml
"""


def test_parse_robots_groups():
    groups = anoobis.parse_robots(ROBOTS)
    assert [tokens for tokens, _ in groups] == [('*',), ('gptbot',), ('imagesiftbot',), ('velenpublicwebcrawler',),
                                                ('baiduspider', 'petalbot')]
    assert groups[2][1] == []        # Crawl-delay only: Velen's Disallow is not ImagesiftBot's
    assert groups[4][1] == [(False, '/'), (True, '/about')]


@pytest.mark.parametrize('user_agent, path, expected', [
    (DESKTOP, '/u/someone', True), (DESKTOP, '/u/public', False),      # the longer Allow wins
    (DESKTOP, '/post/5/options', True), (DESKTOP, '/post/5', False),
    (DESKTOP, '/exact', True), (DESKTOP, '/exact/more', False), (DESKTOP, '/c/news', False),
    ('Mozilla/5.0 (compatible; GPTBot/1.2; +https://openai.com/gptbot)', '/c/news', True),
    ('Mozilla/5.0 (compatible; ImagesiftBot)', '/c/news', False),     # its own group has no rules
    ('Mozilla/5.0 (compatible; PetalBot)', '/c/news', True), ('PetalBot', '/about', False),
])
def test_disallowed_by(user_agent, path, expected):
    assert anoobis.disallowed_by(anoobis.parse_robots(ROBOTS), user_agent, path) is expected


def test_groups_naming_the_same_agent_are_combined():
    groups = anoobis.parse_robots('User-agent: GPTBot\nDisallow: /a\n\nUser-agent: GPTBot\nDisallow: /b\n')
    assert anoobis.disallowed_by(groups, 'GPTBot/1.2', '/a') and anoobis.disallowed_by(groups, 'GPTBot/1.2', '/b')


def test_an_allow_wins_a_tie():
    groups = anoobis.parse_robots('User-agent: *\nDisallow: /a\nAllow: /a\n')
    assert not anoobis.disallowed_by(groups, DESKTOP, '/a')


def test_no_groups_disallow_nothing():
    assert anoobis.parse_robots('') == anoobis.parse_robots('Sitemap: https://example.com/s.xml') == []
    assert not anoobis.disallowed_by([], DESKTOP, '/u/x')


def test_the_sites_robots_is_parsed_once_a_while(on):  # noqa: F811
    with on.test_request_context('/'), patch('app.anoobis.robots_text', wraps=anoobis.robots_text) as text, \
            patch('app.anoobis._now', return_value=1000.0) as now:
        assert anoobis.robots_disallowed(DESKTOP, '/u/someone')
        assert not anoobis.robots_disallowed(DESKTOP, '/c/news')
        assert text.call_count == 1
        now.return_value = 1000.0 + anoobis.ROBOTS_CACHE_SECONDS
        anoobis.robots_disallowed(DESKTOP, '/c/news')
        assert text.call_count == 2


def test_robots_is_noted_for_signed_out_clients(classifier, on):  # noqa: F811
    noted = classifier.post('/v1/robots').respond(json={'noted': True})
    response = on.test_client().get('/robots.txt', headers={'User-Agent': 'scraper/1.0'})
    assert response.status_code == 200 and 'Disallow: /u/' in response.get_data(as_text=True)
    assert noted.call_count == 1


def test_robots_is_not_noted_without_a_classifier(on):  # noqa: F811
    with respx.mock(assert_all_called=False) as router:
        assert on.test_client().get('/robots.txt').status_code == 200
        assert not router.calls


def test_robots_is_not_noted_for_members(classifier, on):  # noqa: F811
    noted = classifier.post('/v1/robots').respond(json={'noted': True})
    user = make_user(make_instance('test.piefed.local'), 'reader', local=True)
    db.session.commit()
    forget_login()
    client = on.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    assert client.get('/robots.txt').status_code == 200
    assert not noted.called


# --- the honeypot link -------------------------------------------------------------------------------------------------

CROSS_SITE_CLICK = {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-User': '?1', 'Sec-Fetch-Mode': 'navigate'}


@pytest.fixture
def honeypot_store(app):
    """The honeypot's own hits and bans, cleared on both sides: three visits from the test client's address would
    ban it from every other test's pages for four weeks."""
    store = app_pkg.state_redis_client

    def clear():
        for pattern in ('honeypot:*', 'ban:*'):
            keys = store.keys(pattern)
            if keys:
                store.delete(*keys)
    clear()
    yield store
    clear()


@pytest.mark.parametrize('respond, trapped', [
    (lambda route: route.respond(json={'listed': True}), True),
    (lambda route: route.respond(json={'listed': False}), False),
    (lambda route: route.mock(side_effect=httpx.ConnectError('down')), True),
])
def test_note_honeypot_asks_as_for_the_hidden_link(classifier, on, respond, trapped):  # noqa: F811
    route = classifier.post('/v1/trap')
    respond(route)
    with context(on):
        assert anoobis.note_honeypot() is trapped
    assert route.call_count == 1


@pytest.mark.parametrize('headers', [
    CROSS_SITE_CLICK,
    {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-User': '?1'},
    {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Dest': 'iframe'},        # another site's iframe: forced, not followed
    {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Dest': 'document'},      # another site's redirect, no click
    {'Sec-Fetch-Site': 'same-site', 'Sec-Fetch-Dest': 'script'},         # a sibling host's page
    {'Sec-Fetch-Site': 'same-origin', 'Sec-Fetch-User': '?1'},           # a /honey link in a post, clicked
])
def test_note_honeypot_spares_a_person_who_clicked_a_link_elsewhere(classifier, on, headers):  # noqa: F811
    route = classifier.post('/v1/trap').respond(json={'listed': True})
    with context(on, headers=headers):
        assert anoobis.note_honeypot() is False
    assert not route.called


@pytest.mark.parametrize('headers', [
    {'Sec-Fetch-Site': 'none', 'Sec-Fetch-User': '?1'},       # from no page: a list of URLs
    {'Sec-Fetch-Site': 'same-origin'},                        # the hidden link, read and fetched by a program
    {},                                                       # no fetch headers: not a browser
])
def test_note_honeypot_tells_on_anything_else(classifier, on, headers):  # noqa: F811
    route = classifier.post('/v1/trap').respond(json={'listed': True})
    with context(on, headers=headers):
        assert anoobis.note_honeypot() is True
    assert route.call_count == 1


def test_note_honeypot_without_a_classifier_tells_no_one(on):  # noqa: F811
    with context(on):
        assert anoobis.note_honeypot() is False


def test_note_honeypot_spares_a_pass_holder(classifier, on):  # noqa: F811
    route = classifier.post('/v1/trap').respond(json={'listed': True})
    with context(on), patch('app.anoobis.passed', return_value=True):
        assert anoobis.note_honeypot() is False
    assert not route.called


def test_the_honeypot_sends_a_crawler_to_the_tarpit_on_its_first_visit_and_counts_it(classifier, on, redis, honeypot_store):  # noqa: F811
    trap = classifier.post('/v1/trap').respond(json={'listed': True})
    response = on.test_client().get('/honey/42', headers={'User-Agent': DESKTOP})
    assert response.status_code == 302 and response.headers['Location'] == '/maze/'
    assert trap.call_count == 1
    usage = anonymous_usage_24h(anoobis_now())
    assert usage.verdicts == {'class:likely-malicious': 1, 'signal:likely-malicious:honeypot': 1}
    assert (usage.trap_hits, usage.trap_addresses, usage.visitors, usage.page_views) == (1, 1, 0, 0)


def test_the_honeypot_without_a_tarpit_lists_and_answers_gibberish(classifier, on, monkeypatch, redis, honeypot_store):  # noqa: F811
    monkeypatch.setitem(on.config, 'ANOOBIS_TARPIT_URL', '')
    classifier.post('/v1/trap').respond(json={'listed': True})
    response = on.test_client().get('/honey', headers={'User-Agent': DESKTOP})
    assert response.status_code == 200 and response.get_data(as_text=True)
    assert anonymous_usage_24h(anoobis_now()).verdicts == {'class:likely-malicious': 1, 'signal:likely-malicious:honeypot': 1}


def test_the_honeypot_spares_a_verified_crawler(classifier, on, redis, honeypot_store):  # noqa: F811
    classifier.post('/v1/trap').respond(json={'listed': False})
    response = on.test_client().get('/honey/42', headers={'User-Agent': GOOGLEBOT})
    assert response.status_code == 200
    usage = anonymous_usage_24h(anoobis_now())
    assert usage.verdicts == {} and usage.trap_hits == 1


def test_the_honeypot_spares_a_person_who_clicked_a_posted_link(classifier, on, redis, honeypot_store):  # noqa: F811
    trap = classifier.post('/v1/trap').respond(json={'listed': True})
    response = on.test_client().get('/honey/42', headers={'User-Agent': DESKTOP, **CROSS_SITE_CLICK})
    assert response.status_code == 200 and not trap.called


def test_the_honeypot_without_a_classifier_only_counts(on, redis, honeypot_store):  # noqa: F811
    response = on.test_client().get('/honey', headers={'User-Agent': DESKTOP})
    assert response.status_code == 200
    usage = anonymous_usage_24h(anoobis_now())
    assert usage.verdicts == {} and usage.trap_hits == 1


# --- an ancient browser on what gets no verdict (the Owner, 2026-12-13: tarpitted everywhere) ------------------------------

ANCIENT = {'ancient': True}


def ancient(router, reply=ANCIENT):
    return router.post('/v1/ancient').respond(json=reply)


@pytest.mark.parametrize('path', ['/auth/login', '/auth/register', '/about', '/privacy', '/api/alpha/site', '/'])
def test_an_ancient_browser_is_sent_to_the_tarpit_where_no_verdict_is_asked(classifier, on, redis, path):  # noqa: F811
    route, verdict = ancient(classifier), answer(classifier, anoobis.MALICIOUS)
    headers = {'User-Agent': DESKTOP, **({'Accept': 'application/activity+json'} if path == '/' else {})}
    response = on.test_client().get(path, headers=headers)
    assert response.status_code == 302 and response.headers['Location'] == '/maze/'
    assert route.call_count == 1 and not verdict.called
    sent = json.loads(route.calls.last.request.content)
    assert sent['user_agent'] == DESKTOP and sent['address']
    counts = redis.hgetall(VERDICTS_KEY.format(hour=hour_bucket(anoobis_now())))
    assert {(k.decode() if isinstance(k, bytes) else k): int(v) for k, v in counts.items()} == {
        'class:likely-malicious': 1, 'signal:likely-malicious:ancient-browser': 1}


def test_a_post_from_an_ancient_browser_is_sent_on_with_a_303(classifier, on):  # noqa: F811
    ancient(classifier)
    response = on.test_client().post('/auth/login', headers={'User-Agent': DESKTOP}, data={'user_name': 'x'})
    assert response.status_code == 303 and response.headers['Location'] == '/maze/'


def test_htmx_from_an_ancient_browser_gets_the_tarpit_as_hx_redirect(classifier, on):  # noqa: F811
    ancient(classifier)
    response = on.test_client().get('/auth/login', headers={'User-Agent': DESKTOP, 'HX-Request': 'true'})
    assert response.status_code == 204 and response.headers['HX-Redirect'] == '/maze/'


@pytest.mark.parametrize('reply', [{'ancient': False}, {'ancient': 'yes'}, {}, ['x']])
def test_a_current_browser_or_an_odd_answer_gets_the_open_page(classifier, on, redis, reply):  # noqa: F811
    route = ancient(classifier, reply)
    assert on.test_client().get('/api/alpha/site', headers={'User-Agent': DESKTOP}).status_code != 302
    assert route.call_count == 1
    assert not redis.hgetall(VERDICTS_KEY.format(hour=hour_bucket(anoobis_now())))


NAMELESS = {'ancient': False, 'signals': ['no-name']}


@pytest.mark.parametrize('path', ['/auth/login', '/auth/register'])
@pytest.mark.parametrize('agent', ['Mozilla/5.0', 'SomeClient/1.1', ''])
def test_any_signal_on_the_sign_in_pages_is_sent_to_the_tarpit(classifier, on, redis, path, agent):  # noqa: F811
    route = ancient(classifier, NAMELESS)
    response = on.test_client().get(path, headers={'User-Agent': agent})
    assert response.status_code == 302 and response.headers['Location'] == '/maze/'
    assert json.loads(route.calls.last.request.content)['sign_in'] is True
    counts = redis.hgetall(VERDICTS_KEY.format(hour=hour_bucket(anoobis_now())))
    assert {(k.decode() if isinstance(k, bytes) else k): int(v) for k, v in counts.items()} == {
        'class:likely-malicious': 1, 'signal:likely-malicious:no-name': 1}


@pytest.mark.parametrize('path', ['/privacy', '/api/alpha/site', '/auth/reset_password_request'])
def test_signals_are_ignored_on_the_other_open_pages(classifier, on, redis, path):  # noqa: F811
    route = ancient(classifier, NAMELESS)
    assert on.test_client().get(path, headers={'User-Agent': DESKTOP}).headers.get('Location') != '/maze/'
    assert route.call_count == 1 and json.loads(route.calls.last.request.content)['sign_in'] is False
    assert not redis.hgetall(VERDICTS_KEY.format(hour=hour_bucket(anoobis_now())))


@pytest.mark.parametrize('reply', [{'ancient': False}, {'signals': []}, {'signals': 'no-name'}, {'signals': [5, 'Bad Name']}])
def test_no_usable_signal_gets_the_sign_in_page(classifier, on, reply):  # noqa: F811
    ancient(classifier, reply)
    with on.test_request_context('/auth/login', headers={'User-Agent': DESKTOP}):
        assert not anoobis.ancient_elsewhere()


def test_a_classifier_that_fails_lets_the_open_page_through(classifier, on):  # noqa: F811
    classifier.post('/v1/ancient').mock(side_effect=httpx.ConnectTimeout('slow'))
    assert on.test_client().get('/api/alpha/site', headers={'User-Agent': DESKTOP}).status_code != 302
    classifier.post('/v1/ancient').respond(404)
    assert on.test_client().get('/api/alpha/site', headers={'User-Agent': DESKTOP}).status_code != 302   # an older classifier


@pytest.mark.parametrize('path, headers', [
    ('/static/nothing.css', {'User-Agent': DESKTOP}),                                # a file a page loads
    ('/api/alpha/site', {'User-Agent': 'http.rb/5.2.0 (Mastodon/4.3.2; +https://mastodon.example/)'}),   # names itself
    ('/api/alpha/site', {'User-Agent': ''}),
    ('/api/alpha/site', {'User-Agent': DESKTOP, 'Authorization': 'Bearer abc'}),     # an app with a token
])
def test_what_is_not_asked_about(classifier, on, path, headers):  # noqa: F811
    route = ancient(classifier)
    assert on.test_client().get(path, headers=headers).status_code != 302
    assert not route.called


def test_the_hidden_link_is_not_asked_about(classifier, on):  # noqa: F811
    route = ancient(classifier)
    classifier.post('/v1/trap').respond(json={'listed': True})
    response = on.test_client().get(trap_link(on), headers={'User-Agent': DESKTOP})
    assert response.status_code == 302 and response.headers['Location'] == '/maze/'
    assert not route.called


def test_members_onion_visitors_and_passes_are_not_asked_about(classifier, on):  # noqa: F811
    route = ancient(classifier)
    user = make_user(make_instance('test.piefed.local'), 'reader', local=True)
    db.session.commit()
    with on.test_request_context('/auth/login', headers={'User-Agent': DESKTOP}), \
            patch('app.anoobis.is_onion_request', return_value=True):
        assert not anoobis.ancient_elsewhere()
    with on.test_request_context('/auth/login', headers={'User-Agent': DESKTOP}), \
            patch('app.anoobis.passed', return_value=True):
        assert not anoobis.ancient_elsewhere()
    forget_login()
    member = on.test_client()
    with member.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    assert member.get('/api/alpha/site', headers={'User-Agent': DESKTOP}).status_code != 302
    assert not route.called


def test_without_a_tarpit_or_a_classifier_nothing_is_asked(classifier, on, monkeypatch):  # noqa: F811
    route = ancient(classifier)
    monkeypatch.setitem(on.config, 'ANOOBIS_TARPIT_URL', '')
    assert on.test_client().get('/api/alpha/site', headers={'User-Agent': DESKTOP}).status_code != 302
    monkeypatch.setitem(on.config, 'ANOOBIS_TARPIT_URL', '/maze/')
    monkeypatch.setitem(on.config, 'ANOOBIS_CLASSIFIER_URL', '')
    assert on.test_client().get('/api/alpha/site', headers={'User-Agent': DESKTOP}).status_code != 302
    monkeypatch.setitem(on.config, 'ANOOBIS', False)
    monkeypatch.setitem(on.config, 'ANOOBIS_CLASSIFIER_URL', BASE + '/')
    assert on.test_client().get('/api/alpha/site', headers={'User-Agent': DESKTOP}).status_code != 302
    assert not route.called


def test_a_guarded_page_still_asks_for_a_verdict_not_the_ancient_check(classifier, on):  # noqa: F811
    route, verdict = ancient(classifier), answer(classifier, anoobis.HUMAN)
    response = on.test_client().get('/modlog', headers={'User-Agent': DESKTOP})
    assert response.status_code == 302 and response.headers['Location'].startswith('/anoobis')
    assert verdict.call_count == 1 and not route.called


def test_the_gate_asks_nothing_with_the_challenge_off_or_of_a_member(classifier, on, monkeypatch):  # noqa: F811
    from app import anoobis_gate
    route = classifier.post('/v1/ancient').respond(json=ANCIENT)
    user = make_user(make_instance('test.piefed.local'), 'poster', local=True)
    db.session.commit()
    with on.test_request_context('/auth/login', method='POST', headers={'User-Agent': DESKTOP}):
        login_user(user)
        assert anoobis_gate.challenge_signed_out() is None
    monkeypatch.setitem(on.config, 'ANOOBIS', False)
    with on.test_request_context('/auth/login', method='POST', headers={'User-Agent': DESKTOP}):
        assert anoobis_gate.challenge_signed_out() is None
    assert not route.called
