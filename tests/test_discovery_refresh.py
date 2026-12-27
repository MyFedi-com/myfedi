"""Interop D24: the daily refresh cleans what the directories send, filters it, caps it, upserts it on
actor_url, and forgets what nobody has listed for 30 days."""
import logging
from datetime import timedelta

import pytest
from cachelib import SimpleCache
from sqlalchemy import event

from app import cache, db
from app.discovery import filters, refresh, sources
from app.discovery.filters import request_host
from app.discovery.refresh import clean_entries, refresh_discovery
from app.models import Domain, utcnow
from app.tables.discovery import DiscoveryEntry
from tests.discovery_fixtures import fresh_cache, nobody_excluded  # noqa: F401
from tests.factories import make_banned_instance

NOW = utcnow()


pytestmark = pytest.mark.usefixtures('fresh_cache')


@pytest.fixture
def only(monkeypatch):
    """Every fetcher returns nothing unless the test installs one; no isolation list is fetched."""
    monkeypatch.setattr(refresh, 'peertube_isolated_hosts', lambda: frozenset())
    for source in list(refresh.FETCHERS):
        monkeypatch.setitem(refresh.FETCHERS, source, lambda exclude: [])

    def install(source, result):
        monkeypatch.setitem(refresh.FETCHERS, source, result if callable(result) else (lambda exclude: result))
    return install


def entry(name='Linux Videos', host='tube.example', slug=None, **changes):
    values = {'kind': 'community', 'platform': 'peertube',
              'actor_url': f'https://{host}/video-channels/{slug or name.lower().replace(" ", "_")}',
              'name': name, 'host': host, 'avatar': None, 'followers': 1, 'nsfw': False, 'source': 'sepiasearch'}
    values.update(changes)
    return values


def test_an_upsert_is_idempotent_and_keeps_first_seen(app, db_session, only):
    only('sepiasearch', [entry(followers=1)])
    refresh_discovery(now=NOW - timedelta(days=2))
    only('sepiasearch', [entry(followers=7)])

    result = refresh_discovery(now=NOW)

    row = DiscoveryEntry.query.one()
    assert result['sepiasearch'] == 1
    assert row.followers == 7
    assert row.first_seen == NOW - timedelta(days=2)
    assert row.last_seen == NOW


def test_an_entry_without_followers_is_stored_with_zero(app, db_session, only):
    missing = entry(name='No count')
    del missing['followers']
    only('sepiasearch', [missing, entry(name='Bad count', slug='bad', followers='12')])

    refresh_discovery(now=NOW)

    assert {row.name: row.followers for row in DiscoveryEntry.query.all()} == {'No count': 0, 'Bad count': 0}


def test_entries_not_seen_for_thirty_days_expire(app, db_session, only):
    db.session.add_all([
        DiscoveryEntry(kind='community', platform='peertube', actor_url='https://old.example/video-channels/a',
                       name='Old', host='old.example', source='sepiasearch',
                       first_seen=NOW - timedelta(days=40), last_seen=NOW - timedelta(days=31)),
        DiscoveryEntry(kind='community', platform='peertube', actor_url='https://new.example/video-channels/b',
                       name='Recent', host='new.example', source='sepiasearch',
                       first_seen=NOW - timedelta(days=40), last_seen=NOW - timedelta(days=29))])
    db.session.commit()

    result = refresh_discovery(now=NOW)

    assert result['expired'] == 1
    assert [row.name for row in DiscoveryEntry.query.all()] == ['Recent']


def test_a_failing_source_keeps_its_entries_and_the_others_still_run(app, db_session, only):
    db.session.add(DiscoveryEntry(kind='community', platform='peertube', actor_url='https://t.example/video-channels/k',
                                  name='Kept', host='t.example', source='sepiasearch',
                                  first_seen=NOW - timedelta(days=10), last_seen=NOW - timedelta(days=10)))
    db.session.commit()

    def broken(exclude):
        raise sources.DiscoverySourceError('down')
    only('sepiasearch', broken)
    only('joinmastodon', [entry(name='Ann', host='m.example', kind='person', platform='mastodon',
                                actor_url='https://m.example/users/ann', source='joinmastodon')])

    result = refresh_discovery(now=NOW)

    assert result['sepiasearch'] == 'failed'
    assert result['joinmastodon'] == 1
    kept = DiscoveryEntry.query.filter_by(name='Kept').one()
    assert kept.last_seen == NOW - timedelta(days=10)


def test_names_and_urls_are_cleaned(app, db_session):
    rows = [entry(name='  <b>Linux</b>\x00 Videos  ', slug='linux', avatar='https://tube.example/a.png'),
            entry(name='Plain http', host='h.example', actor_url='http://h.example/video-channels/x'),
            entry(name='Script avatar', host='s.example', avatar='javascript:alert(1)'),
            entry(name='Wrong host', host='w.example', actor_url='https://elsewhere.example/video-channels/x'),
            entry(name='   ', host='e.example', slug='blank')]

    cleaned = clean_entries(rows, nobody_excluded)

    assert [(e['name'], e['avatar']) for e in cleaned] == [('Linux Videos', 'https://tube.example/a.png'),
                                                           ('Script avatar', None)]


def test_a_name_loses_c1_control_characters_too(app):
    """clean_name promises control characters removed, and removed only C0 and DEL: a directory row's or a podcast
    feed's U+0080-U+009F (U+009B is a terminal's CSI) reached the stored name and the credit."""
    assert filters.clean_name('Name\x9bwith\x80csi\x9f') == 'Name with csi'


def test_banned_blocked_isolated_and_badly_named_entries_are_dropped(app, db_session, only, monkeypatch):
    make_banned_instance('banned.example')
    db.session.add(Domain(name='blockeddomain.example', banned=True))
    db.session.commit()
    monkeypatch.setattr(refresh, 'peertube_isolated_hosts', lambda: frozenset({'isolated.example'}))
    only('sepiasearch', [entry(name='Fine'), entry(name='Banned', host='banned.example'),
                         entry(name='Blocked', host='blockeddomain.example'),
                         entry(name='Isolated', host='isolated.example'), entry(name='shitposting central')])

    refresh_discovery(now=NOW)

    assert [row.name for row in DiscoveryEntry.query.all()] == ['Fine']


def test_nsfw_is_tagged_from_the_source_or_the_name(app, db_session):
    cleaned = clean_entries([entry(name='Art'), entry(name='Art NSFW', slug='a2'), entry(name='Flagged', nsfw=True)],
                            nobody_excluded)

    assert [(e['name'], e['nsfw']) for e in cleaned] == [('Art', False), ('Art NSFW', True), ('Flagged', True)]


def test_entries_are_capped_per_host_and_per_source(app, db_session, monkeypatch):
    many = [entry(name=f'Channel {i}', slug=f'c{i}') for i in range(25)]
    assert len(clean_entries(many, nobody_excluded)) == refresh.MAX_PER_HOST == 20

    monkeypatch.setattr(refresh, 'MAX_PER_SOURCE', 3)
    spread = [entry(name=f'Channel {i}', host=f'h{i}.example') for i in range(10)]
    assert len(clean_entries(spread, nobody_excluded)) == 3


def test_a_duplicate_actor_in_one_run_is_stored_once(app, db_session, only):
    """Review focus 2: ON CONFLICT DO UPDATE refuses to touch one row twice in one statement."""
    only('sepiasearch', [entry(followers=1), entry(followers=2)])

    result = refresh_discovery(now=NOW)

    assert result['sepiasearch'] == 1
    assert DiscoveryEntry.query.count() == 1


def test_the_isolation_list_is_read_into_lower_case_hosts(app, monkeypatch):
    monkeypatch.setattr(filters, 'retrieve_peertube_block_list', lambda: 'a.example\nB.Example\n\n')

    assert filters.peertube_isolated_hosts() == frozenset({'a.example', 'b.example'})


def test_an_unreachable_isolation_list_is_empty(app, monkeypatch):
    monkeypatch.setattr(filters, 'retrieve_peertube_block_list', lambda: None)

    assert filters.peertube_isolated_hosts() == frozenset()


def test_allowlist_mode_excludes_hosts_not_on_the_list(app, db_session):
    from app.models import AllowedInstances
    from app.utils import set_setting
    set_setting('use_allowlist', True)
    db.session.add(AllowedInstances(domain='allowed.example'))
    db.session.commit()

    assert filters.host_is_excluded('allowed.example', frozenset()) is False
    assert filters.host_is_excluded('other.example', frozenset()) is True


def test_a_banned_ipv6_domain_excludes_every_spelling_of_it(app, db_session):
    """Owner ruling 2026-10-13: [0:0::1] and [::1] are one address, and Domain names hold an IPv6 literal in
    canonical_host's form ('::1'), so the host request_host reads ('0:0::1') is put in that form before the
    banned-Domain comparison, both the per-host query and the in-memory set a refresh reads up front."""
    db.session.add(Domain(name='::1', banned=True))
    db.session.commit()

    assert filters.url_is_excluded('https://[0:0::1]/x') is True
    assert filters.host_is_excluded('0:0:0:0:0:0:0:1', frozenset()) is True
    assert filters.host_is_excluded('0:0::1', frozenset(), filters.banned_domain_names()) is True
    assert filters.host_is_excluded('::2', frozenset(), filters.banned_domain_names()) is False


def test_an_overlong_actor_url_is_skipped_not_fatal(app, db_session, only):
    long_slug = 'x' * filters.URL_LIMIT
    only('sepiasearch', [entry(name='Too long', slug=long_slug), entry(name='Fine')])

    result = refresh_discovery(now=NOW)

    assert result['sepiasearch'] == 1
    assert [row.name for row in DiscoveryEntry.query.all()] == ['Fine']


def test_an_overlong_actor_url_is_logged(app, db_session, caplog):
    long_url = f'https://tube.example/video-channels/{"x" * filters.URL_LIMIT}'
    caplog.set_level(logging.INFO)

    cleaned = clean_entries([entry(name='Too long', actor_url=long_url), entry(name='Fine')], nobody_excluded)

    assert [e['name'] for e in cleaned] == ['Fine']
    assert 'over-long actor_url' in caplog.text
    assert long_url not in caplog.text   # the length and host are enough; the url itself may be huge


def test_an_actor_url_over_the_byte_cap_is_skipped_and_logged(app, db_session, only, caplog):
    """1000 non-ASCII characters fit the 1024-character cap but are about 3000 bytes in UTF-8, over the unique
    index's limit of about 2704: one such row would fail the source's whole upsert. Distinct characters, so
    Postgres cannot compress the index entry under the limit."""
    slug = ''.join(chr(0x4e00 + i) for i in range(1000))
    caplog.set_level(logging.INFO)
    only('sepiasearch', [entry(name='Too many bytes', actor_url=f'https://tube.example/c/{slug}'),
                         entry(name='Fine')])

    result = refresh_discovery(now=NOW)

    assert result['sepiasearch'] == 1
    assert [row.name for row in DiscoveryEntry.query.all()] == ['Fine']
    assert 'over-long actor_url' in caplog.text


def test_a_malformed_url_is_dropped_not_fatal(app, db_session):
    rows = [entry(name='Bad actor', actor_url='https://[bad/a'),
            entry(name='Bad avatar', host='b.example', avatar='https://[bad/a')]

    cleaned = clean_entries(rows, nobody_excluded)

    assert [(e['name'], e['avatar']) for e in cleaned] == [('Bad avatar', None)]


def test_a_source_that_cannot_be_stored_leaves_the_others_and_expiry_running(app, db_session, only, monkeypatch):
    db.session.add(DiscoveryEntry(kind='community', platform='peertube', actor_url='https://old.example/video-channels/a',
                                  name='Old', host='old.example', source='sepiasearch',
                                  first_seen=NOW - timedelta(days=40), last_seen=NOW - timedelta(days=31)))
    db.session.commit()
    only('sepiasearch', [entry(name='Fine')])
    only('joinmastodon', [entry(name='Ann', host='m.example', kind='person', platform='mastodon',
                                actor_url='https://m.example/users/ann', source='joinmastodon')])
    real = refresh.upsert_entries

    def upsert(entries, now):
        if entries and entries[0]['source'] == 'sepiasearch':
            raise RuntimeError('db down')
        return real(entries, now)
    monkeypatch.setattr(refresh, 'upsert_entries', upsert)

    result = refresh_discovery(now=NOW)

    assert result['sepiasearch'] == 'failed'
    assert result['joinmastodon'] == 1
    assert result['expired'] == 1


def test_an_overlong_host_is_skipped(app, db_session):
    host = 'a' * 250 + '.example'

    assert clean_entries([entry(name='Long', host=host)], nobody_excluded) == []


def test_an_isolation_list_that_raises_is_empty(app, monkeypatch):
    def broken():
        raise ValueError('bad json')
    monkeypatch.setattr(filters, 'retrieve_peertube_block_list', broken)

    assert filters.peertube_isolated_hosts() == frozenset()


@pytest.mark.parametrize('url, host', [('https://Ok.Example/x', 'ok.example'), ('https://ok.example./x', 'ok.example'),
                                       ('https://bücher.example/x', 'xn--bcher-kva.example'),
                                       ('https://ok.example:8443/x', 'ok.example'),
                                       ('https://[@ok.example/x', None), ('https://u@ok.example/x', None),
                                       ('https://a.example\\@ok.example/x', None), ('not a url', None), (None, None),
                                       ('https://./x', None), ('https://@../x', None)])
def test_request_host_is_the_host_httpx_connects_to_or_a_refusal(app, url, host):
    assert request_host(url) == host


@pytest.mark.parametrize('url', ['https://bücher.example/feed', 'https://xn--bcher-kva.example/feed',
                                 'https://BÜCHER.example./feed', 'https://XN--BCHER-KVA.example/feed'])
def test_request_host_accepts_an_internationalised_host_in_either_form(app, url):
    assert request_host(url) == 'xn--bcher-kva.example'


@pytest.mark.parametrize('url', ['https://[@ok.example/x', 'https://u@ok.example/x', 'https://a.example\\@ok.example/x',
                                 'https://u@bücher.example/feed', 'https://xn--bcher-kva.example@ok.example/feed',
                                 'https://u@xn--bcher-kva.example/feed', 'not a url', None])
def test_request_host_still_refuses_userinfo_and_parser_disagreement(app, url):
    assert request_host(url) is None


@pytest.mark.parametrize('url', ['https://evil。example/', 'https://evil．example/', 'https://evil｡example/', 'https://ｅｖｉｌ.example/',
                                 'https://ﬁle.example/'])
def test_request_host_refuses_a_host_that_only_httpx_maps_to_another(app, url):
    """httpx's IDNA encoder reads an ideographic, fullwidth or halfwidth full stop as a label separator
    (evil.example), which the stdlib -- and anything judging its host -- does not; a fullwidth letter or a ligature
    fails strict IDNA 2008 encoding."""
    assert request_host(url) is None


@pytest.fixture
def real_cache(app, monkeypatch):
    """The test config's NullCache memoizes nothing: give this test a real one."""
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())


def test_a_failed_isolation_list_is_not_cached_and_a_good_one_is(app, monkeypatch, real_cache):
    answers = iter([None, '', 'a.example', 'b.example'])   # '' is the helper's answer to a non-200
    monkeypatch.setattr(filters, 'retrieve_peertube_block_list', lambda: next(answers))

    assert filters.peertube_isolated_hosts() == frozenset()               # failed: the next refresh retries
    assert filters.peertube_isolated_hosts() == frozenset()
    assert filters.peertube_isolated_hosts() == frozenset({'a.example'})  # read, and kept for a day
    assert filters.peertube_isolated_hosts() == frozenset({'a.example'})


def test_an_isolation_list_that_raises_is_not_cached(app, monkeypatch, real_cache):
    answers = iter([ValueError('bad json'), 'a.example'])

    def listing():
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(filters, 'retrieve_peertube_block_list', listing)

    assert filters.peertube_isolated_hosts() == frozenset()
    assert filters.peertube_isolated_hosts() == frozenset({'a.example'})


def test_a_cleaned_entry_keeps_only_the_entry_keys(app, db_session):
    cleaned = clean_entries([entry(id=99, first_seen='1970-01-01', extra='<script>')], nobody_excluded)

    assert set(cleaned[0]) == set(sources.ENTRY_KEYS)
    assert set(sources.make_entry(kind='community', platform='peertube', actor_url='https://t.example/c', name='n',
                                  host='t.example', avatar=None, followers=0, nsfw=False, source='s')) \
        == set(sources.ENTRY_KEYS)


def test_banned_domains_are_read_once_per_refresh(app, db_session, only):
    db.session.add(Domain(name='blockeddomain.example', banned=True))
    db.session.commit()
    only('sepiasearch', [entry(name=f'Fine {i}', host=f'h{i}.example') for i in range(5)]
         + [entry(name='Blocked', host='blockeddomain.example')])
    domain_queries = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if 'FROM domain' in statement:
            domain_queries.append(statement)
    event.listen(db.engine, 'before_cursor_execute', count)
    try:
        refresh_discovery(now=NOW)
    finally:
        event.remove(db.engine, 'before_cursor_execute', count)

    assert sorted(row.name for row in DiscoveryEntry.query.all()) == [f'Fine {i}' for i in range(5)]
    assert len(domain_queries) == 1


def test_names_with_html_entities_are_stored_as_sent(app, db_session, only):
    """Directory names are plain text: an entity is literal text, not markup, so it is stored unchanged and
    escaped again on render (see test_discovery_search)."""
    only('sepiasearch', [entry(name='Tom &amp; Jerry', slug='tj'),
                         entry(name='&lt;script&gt;alert(1)&lt;/script&gt; Videos', slug='s')])

    refresh_discovery(now=NOW)

    assert sorted(row.name for row in DiscoveryEntry.query.all()) == [
        '&lt;script&gt;alert(1)&lt;/script&gt; Videos', 'Tom &amp; Jerry']


def test_a_source_that_breaks_unexpectedly_is_failed_and_the_others_still_run(app, db_session, only, caplog):
    """Audit L7: not a DiscoverySourceError but any other failure inside a fetcher (a bug, a parser crash). It is
    logged with its traceback, the session is rolled back, and the other sources and the expiry still run."""
    def broken(exclude):
        raise KeyError('a field the parser expected')
    only('sepiasearch', broken)
    only('joinmastodon', [entry(name='Ann', host='m.example', kind='person', platform='mastodon',
                                actor_url='https://m.example/users/ann', source='joinmastodon')])

    with caplog.at_level(logging.ERROR):
        result = refresh_discovery(now=NOW)

    assert result['sepiasearch'] == 'failed'
    assert result['joinmastodon'] == 1 and result['expired'] == 0
    assert any(record.message == 'discovery: sepiasearch failed' and record.exc_info for record in caplog.records)


@pytest.mark.parametrize('junk', ['a string', None, 7, ['a', 'list'], {'kind': 'instance', 'platform': 'peertube'},
                                  {'kind': 'community', 'platform': 'gopher'}])
def test_an_entry_that_is_no_known_kind_or_platform_is_dropped(app, junk):
    """What a directory sends is untrusted: anything but a dict of a known kind and platform is skipped, and the
    entries around it are kept."""
    kept = clean_entries([entry(name='Before'), junk, entry(name='After')], nobody_excluded)
    assert [e['name'] for e in kept] == ['Before', 'After']
