"""Shared fixtures and session set-up for the whole suite: a database and Redis databases per xdist worker, the app and
its clean-up between tests, no outbound httpx requests, no leftover files in the static tree, and which worker runs
which test.

The order at the top matters: the resolver and the environment are set before anything imports the app.
"""
import importlib
import json
import os
import re
import socket
import sys
import time

# The suite's hosts are under .test, .example and .invalid, which no resolver may answer (RFC 2606, RFC 6761). Code
# under test resolves some of them, and a resolver that is slow to give up costs seconds each time, so the suite
# answers "not known" itself. It replaces socket.getaddrinfo here, at import, so a test module that keeps the function
# it found (for its own fake) keeps this one.
_RESOLVER_GETADDRINFO = socket.getaddrinfo
_RESERVED_NAMES = ('.test', '.example', '.invalid')


def _getaddrinfo_knowing_reserved_names(host, *args, **kwargs):
    name = host.decode('ascii', 'replace') if isinstance(host, bytes) else host
    if isinstance(name, str) and name.rstrip('.').lower().endswith(_RESERVED_NAMES):
        raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')
    return _RESOLVER_GETADDRINFO(host, *args, **kwargs)


socket.getaddrinfo = _getaddrinfo_knowing_reserved_names

# Each xdist worker gets a database and a pair of Redis databases of its own, because the fixtures delete every row and
# reset the sequences. This block must run before the app is imported: config.py reads these variables, and
# app/extensions.py builds the Celery app from them, at import time. PYTEST_XDIST_WORKER is 'gw0', 'gw1', ... in a
# worker and absent in a serial run, which keeps the names .env.test gives.
XDIST_WORKER = os.environ.get('PYTEST_XDIST_WORKER')

# Redis has 16 databases and .env.test uses 0 and 1, so worker n takes 2n+2 and 2n+3: seven workers at most, which
# run_tests.sh enforces.
REDIS_DBS_PER_WORKER = 2
MAX_XDIST_WORKERS = 7


def worker_index(worker):
    """0 for 'gw0', 1 for 'gw1', None for anything that is not a numbered worker.

    None, not 0, for xdist's controller ('master'): as 0 it would drop and rebuild gw0's database under a running
    worker.
    """
    if not worker:
        return None
    digits = ''.join(character for character in worker if character.isdigit())
    return int(digits) if digits else None


def worker_database_url(url, worker):
    """The worker's own copy of the test database: `pyfedi_gw0_test`. The name keeps its `_test` ending, which
    `is_disposable_database_url` insists on.
    """
    index = worker_index(worker)
    if not url or index is None:
        return url
    base, _, name = url.rpartition('/')
    stem = name[:-len('_test')] if name.endswith('_test') else name
    return f'{base}/{stem}_gw{index}_test'


def worker_redis_url(url, worker, offset):
    """The same Redis server, a database of this worker's own."""
    index = worker_index(worker)
    if not url or index is None:
        return url
    base, _, _db = url.rpartition('/')
    return f'{base}/{REDIS_DBS_PER_WORKER * index + 2 + offset}'


# The migrated database every worker's copy is made from. None in a serial run, which copies nothing.
TEMPLATE_DATABASE_URL = os.environ.get('TEST_DATABASE_URL') if XDIST_WORKER else None

if XDIST_WORKER:
    for _name, _offset in (('CELERY_BROKER_URL', 0), ('RESULT_BACKEND', 0),
                           ('CACHE_REDIS_URL', 1)):
        if os.environ.get(_name):
            os.environ[_name] = worker_redis_url(os.environ[_name], XDIST_WORKER, _offset)
    for _name in ('DATABASE_URL', 'TEST_DATABASE_URL'):
        if os.environ.get(_name):
            os.environ[_name] = worker_database_url(os.environ[_name], XDIST_WORKER)

import boto3
import fakeredis
import httpx
import pytest
import respx
from moto import mock_aws
from pyld import jsonld
from werkzeug.http import http_date
from xdist.scheduler import LoadScopeScheduling

# The app before config: config.py imports app.constants, which loads the app package, which imports Config, so
# starting from config.py is a circular import. By import_module, so as not to bind the name `app`, which the fixture
# below takes.
importlib.import_module('app')

# Fixtures more than one test module requests, by name rather than by import. Here, not in a conftest.py at the
# repository root: these modules import the app, which must come after the environment set up above.
pytest_plugins = [
    'tests.sharding',   # --shard=I/N: one machine's share of a split run (CI)
    'tests.shared_fixtures.admin_domain_branding',
    'tests.shared_fixtures.admin_reports',
    'tests.shared_fixtures.admin_site_profile',
    'tests.shared_fixtures.ap_new_instance_profile',
    'tests.shared_fixtures.api_post_actions',
    'tests.shared_fixtures.api_routes_post',
    'tests.shared_fixtures.api_search_resolve',
    'tests.shared_fixtures.branding_pages',
    'tests.shared_fixtures.c3_golden_documents',
    'tests.shared_fixtures.community_add_post',
    'tests.shared_fixtures.community_kind_rules',
    'tests.shared_fixtures.nsfw_shown',
    'tests.shared_fixtures.community_show',
    'tests.shared_fixtures.connections',
    'tests.shared_fixtures.atproto',
    'tests.shared_fixtures.custom_themes_admin',
    'tests.shared_fixtures.discovery',
    'tests.shared_fixtures.front_page_view_filters',
    'tests.shared_fixtures.hidden_routes',
    'tests.shared_fixtures.hosted_url_lookup',
    'tests.shared_fixtures.instance_visible_here',
    'tests.shared_fixtures.local_only_actors_hidden',
    'tests.shared_fixtures.local_only_invisible',
    'tests.shared_fixtures.local_only_outbound',
    'tests.shared_fixtures.login_gate',
    'tests.shared_fixtures.main_front_page',
    'tests.shared_fixtures.mastodon_statuses',
    'tests.shared_fixtures.media_probe',
    'tests.shared_fixtures.media_upload',
    'tests.shared_fixtures.microblog_live',
    'tests.shared_fixtures.models_post_new_branches',
    'tests.shared_fixtures.models_post_reply_new',
    'tests.shared_fixtures.no_http_to_hosted',
    'tests.shared_fixtures.onion_feeds_hidden',
    'tests.shared_fixtures.onion_guard_limits',
    'tests.shared_fixtures.onion_hidden_api_ids',
    'tests.shared_fixtures.onion_hidden_on_clearnet',
    'tests.shared_fixtures.onion_media_fill',
    'tests.shared_fixtures.onion_pow',
    'tests.shared_fixtures.onion_unlinkable_ip',
    'tests.shared_fixtures.peertube_video',
    'tests.shared_fixtures.per_domain_actor_documents',
    'tests.shared_fixtures.per_domain_ap_routes',
    'tests.shared_fixtures.per_domain_creation',
    'tests.shared_fixtures.per_domain_feed_creation',
    'tests.shared_fixtures.per_domain_html_routes',
    'tests.shared_fixtures.per_domain_object_ids',
    'tests.shared_fixtures.podcast',
    'tests.shared_fixtures.post_replies',
    'tests.shared_fixtures.shared_post_upload',
    'tests.shared_fixtures.storefront_api',
    'tests.shared_fixtures.storefront_presentation',
    'tests.shared_fixtures.three_domains',
    'tests.shared_fixtures.two_domains',
    'tests.shared_fixtures.user_files_notifications',
    'tests.shared_fixtures.user_moderation',
    'tests.shared_fixtures.visibility_moderation',
    'tests.shared_fixtures.visibility_reply_tree',
    'tests.shared_fixtures.visibility_single_object',
    'tests.shared_fixtures.vote_direction_route',
]

from app import celery
from app.activitypub.ld_contexts import ld_document_loader
from config import Config
from tests import lemmy_v4_client, private_static, static_leak_gate, worker_exit
from tests.factories import a_keypair
import app.models as app_models
from app import usage_stats

TEST_DATABASE_URL = os.environ.get('TEST_DATABASE_URL')


def is_disposable_database_url(url):
    """True if `url` names a database whose name marks it as disposable.

    db_session deletes every row of this database, so a name that merely contains "test" ("contest_archive"), or a
    query string that does ("...pyfedi_prod?application_name=pytest_test"), must not pass: the name itself must end
    with "_test".
    """
    if not url:
        return False
    stripped_url = re.split(r'[?#]', url, maxsplit=1)[0]
    segment = stripped_url.rsplit('/', 1)[-1]
    return segment.endswith('_test')


def build_worker_database(url, template_url):
    """Give this worker a database of its own, copied from the migrated one.

    `CREATE DATABASE ... TEMPLATE` is a file copy, much faster than replaying the migrations. It is rebuilt every
    session: a reused copy falls behind as soon as a migration is added, and then fails as a broken test.

    The advisory lock serializes the workers, which all arrive here at once. PostgreSQL refuses to copy a database
    that anything is connected to, and no worker connects to the template, so any session on it is a stray (an
    earlier run's, or a psql left open) and is closed first. A stray can reconnect in between, hence the retries.
    """
    from sqlalchemy import create_engine

    base, _, name = url.rpartition('/')
    template = template_url.rpartition('/')[2]
    # It drops the database it is about to build, so being pointed at the template would delete what every other worker
    # is copying from.
    if name == template:
        raise RuntimeError(
            f'refusing to rebuild {name}: it is the template every worker copies '
            f'from. The worker database url was not rewritten, so '
            f'PYTEST_XDIST_WORKER did not name a numbered worker.')
    engine = create_engine(f'{base}/postgres', isolation_level='AUTOCOMMIT')
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql('SELECT pg_advisory_lock(%(key)s)',
                                       {'key': 8_675_309})
            try:
                connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                last_error = None
                for _attempt in range(3):
                    connection.exec_driver_sql(
                        'SELECT pg_terminate_backend(pid) FROM pg_stat_activity'
                        ' WHERE datname = %(template)s AND pid <> pg_backend_pid()',
                        {'template': template})
                    try:
                        connection.exec_driver_sql(
                            f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
                        break
                    except Exception as error:  # pragma: no cover - a racing stray
                        last_error = error
                else:  # pragma: no cover - environment fault
                    raise RuntimeError(
                        f'could not copy {template} into {name} in three attempts: '
                        f'{last_error}. Something keeps reconnecting to {template} '
                        f'-- nothing in a parallel run should.') from last_error
            finally:
                connection.exec_driver_sql('SELECT pg_advisory_unlock(%(key)s)',
                                           {'key': 8_675_309})
    finally:
        engine.dispose()


class TestConfig(Config):
    """Test configuration. Inherits the real Config so tests exercise real settings."""
    TESTING = True
    WTF_CSRF_ENABLED = False
    MAIL_SUPPRESS_SEND = True
    SQLALCHEMY_DATABASE_URI = TEST_DATABASE_URL
    CACHE_TYPE = 'NullCache'
    ERROR_COUNTS = False   # every test that logs a warning would leave a row; tests/test_error_counts.py turns it on
    CACHE_NO_NULL_WARNING = True   # the suite chooses NullCache; flask-caching warns about it at init
    SERVER_NAME = 'test.piefed.local'
    # Flask-Limiter's init_app() copies RATELIMIT_ENABLED onto the shared `limiter` every time create_app() runs, and
    # config.py defaults it to True: without this, any test that builds its own app would turn the limiter back on for
    # later tests.
    RATELIMIT_ENABLED = False
    # In memory: the limits library's Redis storage counts with Lua, which fakeredis lacks without lupa.
    RATELIMIT_STORAGE_OPTIONS = {**Config.RATELIMIT_STORAGE_OPTIONS, 'onion': 'memory://'}


@pytest.fixture(scope='session')
def app():
    """A Flask app bound to the test database, with one app context open for the whole session.

    Skips rather than fails when TEST_DATABASE_URL is unset, so a bare checkout can still run the pure-function
    tests. Use ./scripts/run_tests.sh for the full suite.
    """
    if not TEST_DATABASE_URL:
        pytest.skip('TEST_DATABASE_URL is not set; run ./scripts/run_tests.sh instead')

    # db_session deletes every row of this database
    if not is_disposable_database_url(TEST_DATABASE_URL):
        pytest.fail(f'TEST_DATABASE_URL must name a disposable test database '
                    f'(name ending in "_test"), got {TEST_DATABASE_URL!r}')

    if TEMPLATE_DATABASE_URL:
        build_worker_database(TEST_DATABASE_URL, TEMPLATE_DATABASE_URL)

    from app import create_app
    application = create_app(TestConfig)

    # The old-style names are the ones that count: config.py's own Celery settings are old-style, and Celery raises
    # ImproperlyConfigured when a new-style name has no old-style twin.
    celery.conf.update(
        task_always_eager=True,
        CELERY_ALWAYS_EAGER=True,
        task_eager_propagates=True,
        CELERY_EAGER_PROPAGATES_EXCEPTIONS=True,
    )

    with application.app_context():
        _install_search_expressions(application)
        _clear_seed_rows()
        yield application


def _clear_seed_rows():
    """Start the first test from the empty tables every later one gets from db_session's teardown.

    Some migrations seed rows (the default site_domain row and the instance row it links to). Left in place, only the
    first test of a session would see them, and its `make_instance` would take id 2 or hit the unique domain index.
    """
    from app import db

    db.session.connection().exec_driver_sql(_teardown_sql(db))
    db.session.commit()


def _install_search_expressions(application):
    """Create sqlalchemy_searchable's SQL helpers in the test database.

    `make_searchable` (app/extensions.py) creates them on `create_all`, but this database is built by migrations, and
    without them every `.search()` fails with "function parse_websearch(unknown) does not exist". The statements are
    CREATE OR REPLACE, so running them again is harmless.
    """
    from sqlalchemy import text
    from sqlalchemy_searchable import sql_expressions
    from app import db

    with application.app_context():
        db.session.execute(text(str(sql_expressions)))
        db.session.commit()


_TEARDOWN_SQL_CACHE = []


def _teardown_sql(db):
    """The per-test cleanup statement, built once from the model metadata.

    From db.metadata rather than pg_tables, so alembic_version is left alone: `flask db upgrade` needs it.
    """
    if not _TEARDOWN_SQL_CACHE:
        deletes = ' '.join(f'DELETE FROM "{table.name}";'
                           for table in db.metadata.sorted_tables)
        _TEARDOWN_SQL_CACHE.append(
            'SET LOCAL session_replication_role = replica; '
            + deletes
            + " SELECT setval(c.oid, 1, false) FROM pg_class c"
              " WHERE c.relkind = 'S' AND c.relnamespace = 'public'::regnamespace;")
    return _TEARDOWN_SQL_CACHE[0]


def clear_stale_redis_keys():
    """Delete the Redis keys one test can leave for the next: emptying the tables does not touch Redis, and the next
    test's rows have the same ids. db_session runs this before each test.

    Left alone, the vote quota's counters climb over every run until votes answer 429, and three honeypot visits ban
    the one IP every test client shares, so unrelated pages answer 403.
    """
    from app import redis_client
    if redis_client is not None:
        stale = []
        for pattern in ('votes_cast_*', 'honeypot:*', 'ban:*', 'gpodder_login_fail:*',  # gpodder's per address
                        'lemmy-totp-pending:*', 'signup-code:*', 'signup-sends:*',
                        'usage:*',    # the admin home's usage counts (app/usage_stats.py), recorded by every request
                        'emoji-relay-fetch:*',   # a relayed reaction's origin backing off, per relay and instance
                        'profile-links*', 'profile-update:*',   # a person's links checked, or profile sent, just now
                        'merged_counts:*',   # a merged community page's figures, by community ids (app/merged_page.py)
                        'refreshing_*',   # an actor's refresh under way, per user, community and feed id
                        'gone-inbox:*'):   # an inbox that answered a delivery 410 Gone (app/activitypub/signature.py)
            stale.extend(redis_client.keys(pattern))
        if stale:
            redis_client.delete(*stale)


@pytest.fixture
def db_session(app, request):
    """Give each test a clean database and a clean flask.g.

    It deletes every row rather than roll back a nested transaction, because the code under test commits.

    The session's one app context stays open, so whatever a test puts on g (g.site, g.user) would still be there for
    the next, detached from its session, and raise DetachedInstanceError. Clearing g first prevents that.
    """
    from app import db
    from flask import g

    g.__dict__.clear()

    clear_stale_redis_keys()

    yield db.session

    db.session.rollback()

    # DELETE, not TRUNCATE, which gives every table a new file and is many times slower on tiny tables.
    #
    # session_replication_role = replica turns foreign key triggers off until the COMMIT below, because the schema's
    # foreign keys are cyclic and no deletion order is safe. Only a superuser may set it: the test container's role is
    # one, and an ordinary role on some other database fails here with "permission denied to set parameter".
    #
    # The setval sweep restarts the ids at 1, which fixtures rely on (instance_id=1).
    db.session.connection().exec_driver_sql(_teardown_sql(db))
    db.session.commit()
    # The next test's rows reuse these primary keys, so the session must not keep this test's objects under them:
    # close() drops its identity map, which commit() does not.
    db.session.close()
    _fail_on_abandoned_transactions(db, request.node.nodeid)


def _fail_on_abandoned_transactions(db, nodeid: str) -> None:
    """Fail the test that left a connection idle inside a transaction, and end that connection.

    The worker has a database of its own and the test's session is closed by now, so such a connection was abandoned.
    Postgres keeps its locks, and the next test that changes the schema waits on them forever, past pytest-timeout,
    which cannot interrupt a blocked socket read.
    """
    with db.engine.connect() as connection:
        abandoned = connection.exec_driver_sql(
            "SELECT pid, state, left(query, 200) FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%%'").all()
        for pid, _state, _query in abandoned:
            connection.exec_driver_sql(f'SELECT pg_terminate_backend({int(pid)})')
        connection.commit()
    if abandoned:
        pytest.fail(f'{nodeid} left {len(abandoned)} connection(s) idle in a transaction, holding its locks: '
                    + '; '.join(f'{state}: {query}' for _pid, state, query in abandoned), pytrace=False)


def _row_counts(db) -> dict:
    """Committed rows per table, read on a connection of its own so the test's open session does not count."""
    tables = [table.name for table in db.metadata.sorted_tables]
    sql = ' UNION ALL '.join(f'SELECT \'{name}\', count(*) FROM "{name}"' for name in tables)
    with db.engine.connect() as connection:
        return {name: count for name, count in connection.exec_driver_sql(sql)}


def _app_context_for(application):
    """The context to read the database in: none of its own when an app context is active, else `application`'s.

    A module may override `app` with one that pushes no context. Pushing one over an active context would be wrong:
    Flask-SQLAlchemy scopes db.session to it, so a different session from the test's would be rolled back.
    """
    from contextlib import nullcontext

    from flask import has_app_context
    return nullcontext() if has_app_context() else application.app_context()


@pytest.fixture(autouse=True)
def _app_tests_leave_no_trace(request):
    """A test that uses the session `app` without `db_session` leaves no rows and no app.config change behind.

    Nothing else cleans up after such a test, so whatever it leaves is read by the next test on that worker. Change
    config with monkeypatch.setitem, and add rows only under db_session.

    What it does not see:
    - changed contents: it counts rows per table, so an UPDATE, or a DELETE matched by an INSERT, passes;
    - a change inside a mutable config value: the snapshot is shallow;
    - a change made by a module-, class- or session-scoped fixture, which is set up before this one;
    - a test that requests `app` only through getfixturevalue.
    """
    if 'app' not in request.fixturenames or 'db_session' in request.fixturenames:
        yield
        return
    from app import db
    application = request.getfixturevalue('app')
    config_before = dict(application.config)
    with _app_context_for(application):
        rows_before = _row_counts(db)
    yield
    changed = sorted(key for key in config_before.keys() | application.config.keys()
                     if config_before.get(key, _ABSENT) != application.config.get(key, _ABSENT))
    with _app_context_for(application):
        db.session.rollback()
        left = {name: count - rows_before.get(name, 0) for name, count in _row_counts(db).items()
                if count != rows_before.get(name, 0)}
        problems = []
        if changed:
            problems.append(f'changed app.config {changed} (use monkeypatch.setitem)')
        if left:
            problems.append(f'left rows behind {left} (use db_session)')
        if problems:
            pytest.fail(f'{request.node.nodeid} ' + '; '.join(problems), pytrace=False)
        _fail_on_abandoned_transactions(db, request.node.nodeid)


_ABSENT = object()


@pytest.fixture
def site(db_session):
    """The Site row (id 1) that before_request needs to fill g.site on nearly every request.

    Not autouse: tests that make their own Site row (api_baseline among them) would collide with it. A module opts in
    with `pytestmark = pytest.mark.usefixtures('site')`.
    """
    from tests.factories import make_site
    return make_site()


class _PooledRsaKeys:
    """RsaKeys for SiteDomain's before_insert hook, handing out the factories' pooled pairs."""
    @classmethod
    def generate_keypair(cls) -> tuple[str, str]:
        return a_keypair()


@pytest.fixture(scope='session', autouse=True)
def pooled_domain_keys():
    """SiteDomain's insert hook takes the factories' pool of real key pairs instead of generating one: the suite inserts
    hundreds of domains and almost no test reads their keys. Only app.models' name is replaced; every other caller of
    RsaKeys is untouched.
    """
    previous = app_models.RsaKeys
    app_models.RsaKeys = _PooledRsaKeys
    yield previous  # the class it replaced, for the test of the hook's production path
    app_models.RsaKeys = previous


@pytest.fixture(scope='session', autouse=True)
def disable_rate_limiter():
    """Turn Flask-Limiter off for the suite.

    Its counters live in the test Redis, which outlasts a run, with a lifetime of up to a day: runs on the same day
    would add up until a limited route such as /auth/login answered 429 to every test. A test of a limit turns the
    limiter on itself.
    """
    from app import limiter
    previous = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = previous


@pytest.fixture(scope='session', autouse=True)
def block_outbound_http():
    """Block outbound HTTP that goes through httpx: a request no http_mock route matched raises instead of leaving the
    process. Celery is eager here, so without this a federating test would really deliver.

    Two transports in app/ bypass httpx and are NOT blocked, so a test that reaches them arranges its own isolation:
    - boto3: request `s3_bucket`, or the test calls the real service;
    - smtplib (app/email.py, app/mail_transport.py): patch it in the module under test. MAIL_SUPPRESS_SEND governs
      Flask-Mail only.

    pyld's own JSON-LD loader would use `requests`, but app/activitypub/signature.py installs one that never touches
    the network.

    Never add a route here: respx asks routers in the order they were registered, so this one is asked before
    http_mock and would take precedence over every route a test sets. To see a transport error, register a route with
    side_effect=httpx.ConnectError(...).
    """
    with respx.mock(assert_all_called=False):
        yield


@pytest.fixture
def http_mock():
    """A respx router intercepting all outbound httpx traffic. A route a test registers and never exercises fails it."""
    with respx.mock(assert_all_called=True) as router:
        yield router


@pytest.fixture
def federation_peer(http_mock):
    """Serve webfinger and actor responses for a remote handle: federation_peer('wakko@mastodon.example') returns the
    actor dict, shaped as docs/activitypub_examples/users.md shows real servers send it.

    The domain must not end in '.local', which get_request() refuses before respx sees it.

    Only webfinger and the actor are registered, because http_mock fails a test for a route it never calls. A test
    that must prove delivery passes include_inbox=True and makes its sender with make_user(..., with_keys=True): a
    failed send is only recorded in ActivityPubLog, so without the route nothing fails, and a sender without keys
    never sends at all, which shows up as "RESPX: some routes were not called!".
    """
    def register(handle, include_inbox=False):
        name, domain = handle.lstrip('@').split('@')
        actor_url = f'https://{domain}/users/{name}'
        actor = {
            '@context': 'https://www.w3.org/ns/activitystreams',
            'type': 'Person',
            'id': actor_url,
            'preferredUsername': name,
            'name': name,
            'inbox': f'{actor_url}/inbox',
            'outbox': f'{actor_url}/outbox',
            'followers': f'{actor_url}/followers',
            'publicKey': {
                'id': f'{actor_url}#main-key',
                'owner': actor_url,
                'publicKeyPem': '-----BEGIN PUBLIC KEY-----\nnot-a-real-key\n-----END PUBLIC KEY-----\n',
            },
        }

        http_mock.get(f'https://{domain}/.well-known/webfinger').mock(
            return_value=httpx.Response(200, json={
                'subject': f'acct:{name}@{domain}',
                'links': [{'rel': 'self',
                           'type': 'application/activity+json',
                           'href': actor_url}],
            }))
        http_mock.get(actor_url).mock(return_value=httpx.Response(200, json=actor))
        if include_inbox:
            http_mock.post(f'{actor_url}/inbox').mock(return_value=httpx.Response(202))

        return actor

    return register


@pytest.fixture
def signing_peer(db_session):
    """A remote actor with a real keypair, for tests that send a really signed request (tests/factories.py's
    signed_inbox_post). ap_fetched_at is set so that nothing refreshes the actor, which would be a real fetch under
    eager Celery.
    """
    from app import db
    from app.utils import utcnow
    from tests.factories import make_instance, make_site, make_user
    make_site()
    instance = make_instance('peer.example')
    sender = make_user(instance, 'alice', with_keys=True)
    sender.ap_fetched_at = utcnow()
    db.session.commit()
    return sender


@pytest.fixture
def template_global(app, monkeypatch):
    """`template_global(name, value)` gives templates another global for one test. A macro template Jinja has imported
    keeps the globals it was imported with, so the test also gets a template cache of its own: with the shared one it
    would not see `value` in macros imported before, and later tests would still see it in those it imported first."""
    def give(name, value):
        monkeypatch.setattr(app.jinja_env, 'cache', {})
        monkeypatch.setitem(app.jinja_env.globals, name, value)
    return give


@pytest.fixture(autouse=True)
def onion_redis(monkeypatch):
    """The RAM-only onion store (`app.onion_redis_client`, app/onion_store.py), as a fakeredis of its own for each
    test: the test Redis has no database to spare per xdist worker, and onion state from one test must not reach the
    next. A separate server from `redis_double`'s, so a test can tell which store a key went to."""
    server = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr('app.onion_redis_client', server)
    return server


@pytest.fixture
def redis_double(monkeypatch):
    r"""Patch get_redis_connection and the app's Redis clients so app code reaches one fakeredis.

    `from app.utils import get_redis_connection` binds a new name in the importing module, so each such module is
    patched apart. A new one must be added to the list below, or its tests silently talk to the real, shared test
    Redis. `app.redis_client` and `app.state_redis_client` need one patch each, as they are read at call time.

    Not covered: the rate limiter and the Celery app, built at import time.

    fakeredis runs no Lua without lupa, so a redis-py lock can be taken but not released ("unknown command
    'evalsha'"). For code under `redis_client.lock(...)` use a double whose `lock` returns contextlib.nullcontext(),
    such as `_RedisLockOnlyDouble` in tests/test_inbox_dispatch_votes.py; see "The fakeredis lock limitation" in
    tests/README.md.
    """
    server = fakeredis.FakeRedis(decode_responses=True)
    for module in ('app.utils', 'app.main.routes', 'app.cli', 'app.activitypub.routes'):
        monkeypatch.setattr(f'{module}.get_redis_connection', lambda *args, **kwargs: server)
    monkeypatch.setattr('app.redis_client', server)
    monkeypatch.setattr('app.state_redis_client', server)   # STATE_REDIS_URL: bans, honeypot hits
    return server


class _TimeWithoutSleep:
    """The `time` module as app code sees it under test: `sleep` returns at once, and everything else is looked up on
    the real module at call time, so a test that patches `time.time` still reaches app code.
    """

    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(*args, **kwargs):
        return None


def _no_sleep(*args, **kwargs):
    return None


@pytest.fixture(autouse=True)
def _usage_window_just_warmed(monkeypatch):
    """keep_window_warm counts as just run in every test.

    It runs on a request that records a visit, at most every WARM_EVERY_SECONDS per process, by a module-level clock.
    Unpinned, it fired in whichever test a worker reached once that time had passed. tests/test_usage_stats.py unpins
    it where it is the subject.
    """
    monkeypatch.setattr(usage_stats, '_last_warmed', usage_stats.time.monotonic())


@pytest.fixture(autouse=True)
def _no_real_sleeping_in_app(monkeypatch):
    """No test waits out a retry delay in app code (get_request sleeps for seconds between tries, for example).

    The modules to patch are found among those loaded, so there is no list to keep. Only app code is touched: the
    real `time` module still sleeps, for libraries that poll. A test that wants to see a sleep patches it itself,
    which replaces this patch for that test.
    """
    for name, module in list(sys.modules.items()):
        if module is None or not (name == 'app' or name.startswith('app.')):
            continue
        namespace = vars(module)
        if namespace.get('time') is time:
            monkeypatch.setattr(module, 'time', _TimeWithoutSleep())
        if namespace.get('sleep') is time.sleep:
            monkeypatch.setattr(module, 'sleep', _no_sleep)


@pytest.fixture
def private_static_tree(tmp_path, monkeypatch):
    """Run the test from a scratch directory holding an empty `app/static`.

    App code writes media relative to the working directory, so it lands here instead of in the checkout's served
    tree, and walking `app/static` is quick and shows only the test's files. A module opts in with `pytestmark =
    pytest.mark.usefixtures('private_static_tree')`; a test that reads a repo file must then name it by its module's
    `__file__`.
    """
    for directory in ('media/posts', 'tmp'):
        (tmp_path / 'app' / 'static' / directory).mkdir(parents=True)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def no_real_sleeping(monkeypatch):
    """Make `time.sleep` itself, and app.utils' own binding of it, return at once. The autouse fixture above covers app
    code; this also covers a library or a test that calls the real `time.sleep`. A module opts in with `pytestmark =
    pytest.mark.usefixtures('no_real_sleeping')`.
    """
    monkeypatch.setattr('time.sleep', lambda *a, **k: None)
    monkeypatch.setattr('app.utils.sleep', lambda *a, **k: None)


@pytest.fixture
def s3_bucket():
    """A moto-backed S3 bucket, yielding its name."""
    with mock_aws():
        client = boto3.client('s3', region_name='us-east-1')
        client.create_bucket(Bucket='pyfedi-test')
        yield 'pyfedi-test'


@pytest.fixture
def api_baseline(app, db_session):
    """The small world that the tests/test_api_*.py modules assume, as a SimpleNamespace of its rows.

    - Instances: `instance_local` (id 1, SERVER_NAME) and `instance_remote` (id 2). `site` is id 1.
    - `user1` (id 1): the local account the tests act as. Its password change is dated in the past, so that a token
      made in the same second is not taken for an older one.
    - `user2` (id 2): local, author of the posts and the reply; user1 subscribes to this account.
    - `user3` (id 3): local, no relationship to user1: the one a "subscribe to a new person" test finds.
    - `user4` (id 4): local, and blocks user1. Apart from user3 so that the block does not get in that test's way.
    - `banned_user`, and `banned_community` with a post_count of 0.
    - `community1` (user1 is a member; it has the highest post_count, so ordering by that picks it), `community2` (user2
      is a member; user1 is not, but gets its notifications) and `community3` (user1 is banned from it). All are remote,
      so a lookup by `name@domain` works.
    - `post1` (no subscription) and `post2` (user1 subscribes to it), both in community1; `reply1` on post1.
    - Every local user shows their community posts and comments on their profile.

    No post or reply is deleted.
    """
    from types import SimpleNamespace

    from app import db
    from app.constants import NOTIF_COMMUNITY, NOTIF_POST, NOTIF_USER
    from app.models import (Community, CommunityBan, CommunityMember, NotificationSubscription, Post, PostReply,
                            User, UserBlock, utcnow)
    from datetime import datetime

    from tests.factories import make_community, make_instance, make_post, make_site, make_user

    instance_local = make_instance(app.config['SERVER_NAME'], software='piefed')
    instance_remote = make_instance('remote.piefed.test')
    site = make_site()

    user1 = make_user(instance_local, 'user1', local=True)
    user1.password_updated_at = datetime(2000, 1, 1)
    user2 = make_user(instance_local, 'user2', local=True)
    user3 = make_user(instance_local, 'user3', local=True)
    user4 = make_user(instance_local, 'user4', local=True)
    banned_user = make_user(instance_local, 'banneduser', local=True)
    banned_user.banned = True
    # The person listings these tests read show every post and comment, which is not the default
    # (tests/test_profile_privacy.py)
    for user in (user1, user2, user3, user4, banned_user):
        user.profile_community_posts = user.profile_comments = True
    db.session.commit()

    def remote_community(name, post_count, banned=False):
        community = make_community(name)
        community.instance_id = instance_remote.id
        community.ap_id = f'{name}@{instance_remote.domain}'
        community.ap_domain = instance_remote.domain
        community.ap_profile_id = f'https://{instance_remote.domain}/c/{name}'
        community.post_count = post_count
        community.banned = banned
        db.session.commit()
        return community

    community1 = remote_community('community1', post_count=10)
    community2 = remote_community('community2', post_count=2)
    community3 = remote_community('community3', post_count=1)
    banned_community = remote_community('bannedcommunity', post_count=0, banned=True)

    db.session.add(CommunityMember(user_id=user1.id, community_id=community1.id))
    db.session.add(CommunityMember(user_id=user2.id, community_id=community2.id))
    db.session.add(CommunityBan(user_id=user1.id, community_id=community3.id, banned_by=user1.id))
    db.session.commit()

    post1 = make_post(community1, user2, 'https://remote.piefed.test/posts/1', title='post one')
    post2 = make_post(community1, user2, 'https://remote.piefed.test/posts/2', title='post two')
    db.session.commit()

    reply1 = PostReply(user_id=user2.id, post_id=post1.id, community_id=community1.id, instance_id=user2.instance_id,
                       body='reply one', posted_at=utcnow(), deleted=False)
    db.session.add(reply1)
    db.session.commit()
    # `path` and `root_id` as `new_reply` sets them for a top-level comment: nothing else writes them, and
    # get_reply_list reads every row's path.
    reply1.path = [0, reply1.id]
    reply1.root_id = reply1.id
    db.session.commit()

    db.session.add(NotificationSubscription(name='community2', user_id=user1.id, entity_id=community2.id,
                                            type=NOTIF_COMMUNITY))
    db.session.add(NotificationSubscription(name='post2', user_id=user1.id, entity_id=post2.id, type=NOTIF_POST))
    db.session.add(NotificationSubscription(name='user2', user_id=user1.id, entity_id=user2.id, type=NOTIF_USER))
    db.session.commit()

    db.session.add(UserBlock(blocker_id=user4.id, blocked_id=user1.id))
    db.session.commit()

    return SimpleNamespace(
        instance_local=instance_local, instance_remote=instance_remote, site=site,
        user1=user1, user2=user2, user3=user3, user4=user4, banned_user=banned_user,
        community1=community1, community2=community2, community3=community3, banned_community=banned_community,
        post1=post1, post2=post2,
        reply1=reply1,
    )


@pytest.fixture
def no_network_ld_signing(monkeypatch):
    """Resolve LD signatures' `@context` URLs through production's own loader (app/activitypub/ld_contexts.py), and
    yield the list of URLs it was asked for, so a test can show that signing or verifying really normalized a
    document.

    `requests.get`, which pyld's default loader uses, raises if anything calls it. The loader pyld had is put back
    afterwards.
    """
    resolved = []

    def _recording_loader(url, options=None):
        resolved.append(url)
        return ld_document_loader(url, options)

    previous_loader = jsonld.get_document_loader()
    jsonld.set_document_loader(_recording_loader)

    def _network_forbidden(*args, **kwargs):
        raise AssertionError(
            f'requests.get was called during a test using no_network_ld_signing '
            f'-- the static document loader should have intercepted every '
            f'jsonld.normalize context resolution before this call site '
            f'(pyld.documentloader.requests.requests_document_loader) could ever '
            f'be reached; args={args!r} kwargs={kwargs!r}')

    monkeypatch.setattr('requests.get', _network_forbidden)
    try:
        yield resolved
    finally:
        jsonld.set_document_loader(previous_loader)



def forget_login():
    """Make the next request look its user up again.

    flask-login caches `current_user` as `g._login_user`, and the session-scoped `app` fixture keeps one app context
    open across every request a test makes, so a second client would be answered as whoever made the first. Call it
    whenever a test changes caller.
    """
    from flask import g
    g.pop('_login_user', None)


def unsigned_but_precheck_clean_headers(body_bytes: bytes) -> dict:
    """Digest and Date headers for a request with no Signature header that still clears `HttpSignature.precheck`, for a
    test of what comes after precheck.
    """
    from app.activitypub.signature import HttpSignature
    return {'Digest': HttpSignature.calculate_digest(body_bytes), 'Date': http_date()}


def ld_signed_body(actor, *, signing_key=None, **fields) -> bytes:
    """A JSON-encoded activity body carrying an LD signature by production's own signer, ready to POST.

    The key id is always `actor`'s, which is what the gate resolves the actor from. Pass another private key as
    `signing_key` for a signature that genuinely fails against `actor.public_key`. Use it with
    `no_network_ld_signing`.
    """
    from app.activitypub.signature import LDSignature, default_context
    from tests.factories import inbox_activity
    activity = inbox_activity(actor, **fields)
    activity['@context'] = default_context()
    activity['signature'] = LDSignature.create_signature(
        activity, signing_key if signing_key is not None else actor.private_key,
        f'{actor.ap_profile_id}#main-key')
    return json.dumps(activity).encode('utf8')


SHARED_STATIC_GROUP = 'shared-static'

# Modules that write to the shared static tree through app code (an upload route, `make_image_sizes`) and name no path
# of their own, so touches_shared_static cannot find them from their source. PYFEDI_WATCH_STATIC=1 (below) finds them.
# One too many is harmless: it only costs a little parallelism.
SHARED_STATIC_MODULES = frozenset({
    'tests/test_allowlist_html.py',
    'tests/test_ap_moderation.py',
    'tests/test_community_lifecycle.py',
    'tests/test_custom_themes_admin.py',
    'tests/test_custom_themes_files.py',
    'tests/test_shared_user_bans.py',
    'tests/test_theme_cli.py',
    'tests/test_theme_code.py',
    'tests/test_theme_code_export.py',
    'tests/test_theme_code_import.py',
    'tests/test_utils_context_globals.py',
})

_SHARED_STATIC_MODULES = {}


def touches_shared_static(path):
    """True if this test module names `app/static/`, or is listed in SHARED_STATIC_MODULES.

    The container has one such tree, and one module's upload breaks another's assertion that there is none, so all of
    these modules go to the same worker.
    """
    if path in SHARED_STATIC_MODULES:
        return True
    if path not in _SHARED_STATIC_MODULES:
        try:
            with open(path, encoding='utf8') as handle:
                _SHARED_STATIC_MODULES[path] = 'app/static/' in handle.read()
        except OSError:  # pragma: no cover - a module pytest could not read
            _SHARED_STATIC_MODULES[path] = False
    return _SHARED_STATIC_MODULES[path]


# A measurement mode: PYFEDI_WATCH_STATIC=1 logs each file a test added to or removed from the static tree, by walking
# it before setup and after teardown. Unlike the leak gate below it sees a write that does not go through Python.
# Serial only: under xdist another worker's write would be put down to the test running here.
#
#   podman-compose -f compose.test.yaml exec -T -e PYFEDI_WATCH_STATIC=1 \
#       test-runner pytest tests/ -q -p no:xdist
#   podman-compose -f compose.test.yaml exec -T test-runner \
#       cut -f2 /tmp/static_touchers.txt | cut -d: -f1 | sort -u
#
# Each line is `+` or `-`, the test's node id and the path, tab-separated.
WATCH_STATIC = os.environ.get('PYFEDI_WATCH_STATIC') == '1'
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Absolute, because `private_static_tree` changes the working directory.
STATIC_TREES = tuple(os.path.join(REPO_ROOT, tree)
                     for tree in ('app/static/media', 'app/static/tmp', 'app/static/posts'))
STATIC_TOUCHERS_LOG = '/tmp/static_touchers.txt'


def static_tree_snapshot():
    return static_leak_gate.tree_snapshot(STATIC_TREES)[0]


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    if not WATCH_STATIC:
        return (yield)
    before = static_tree_snapshot()
    try:
        return (yield)
    finally:
        after = static_tree_snapshot()
        if after != before:
            with open(STATIC_TOUCHERS_LOG, 'a', encoding='utf8') as log:
                for path in sorted(after - before):
                    log.write(f'+\t{item.nodeid}\t{path}\n')
                for path in sorted(before - after):
                    log.write(f'-\t{item.nodeid}\t{path}\n')


# The leak gate: a file a test creates in the static tree and does not remove fails that test, and is deleted.
#
# It listens to Python's audit events (tests/static_leak_gate.py) instead of walking the tree. Its cost does not grow
# with the tree, and a test is blamed only for files its own process created: a walk would blame it for another
# worker's file, and delete that file while it is in use.
#
# It cannot see a write that does not go through Python's open and os calls. The session sweep does: the controller
# walks the tree at the start and again after every worker has finished, and a file that appeared in between fails the
# run. It cannot say which test wrote it; PYFEDI_WATCH_STATIC=1 can. It also removes the empty directories the run
# made, which are no failure, as app code makes them in normal use.
STATIC_WRITES = static_leak_gate.StaticWriteTracker(STATIC_TREES)
static_leak_gate.install(STATIC_WRITES)
STATIC_SWEEP_BEFORE = pytest.StashKey()
STATIC_SWEEP_APPEARED = pytest.StashKey()
STATIC_SWEEP_WORKERS = pytest.StashKey()   # what the workers' sweeps of their own trees found
STATIC_SWEEP_OUTPUT = 'static_sweep'


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item):
    STATIC_WRITES.start()
    return (yield)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item, nextitem):
    """Outermost, so every other teardown (fixtures, wrappers) has run."""
    try:
        result = yield
    except BaseException as error:
        leaked = STATIC_WRITES.stop()
        static_leak_gate.remove_files(leaked)
        if leaked:
            error.add_note('It also left these files in the static tree (now deleted):\n'
                           + '\n'.join(leaked))
        raise
    leaked = STATIC_WRITES.stop()
    if leaked:
        static_leak_gate.remove_files(leaked)
        pytest.fail(f'{item.nodeid} left {len(leaked)} file(s) in the static tree '
                    '(deleted now; clean up what the test creates):\n  '
                    + '\n  '.join(leaked), pytrace=False)
    return result


def _is_xdist_worker(config):
    return hasattr(config, 'workerinput')


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    """`tryfirst`: before xdist's own sessionstart starts the workers."""
    if not _is_xdist_worker(session.config) or private_static.enabled():
        session.config.stash[STATIC_SWEEP_BEFORE] = static_leak_gate.tree_snapshot(STATIC_TREES)


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    """`tryfirst`: so the terminal summary, printed after this, can list them."""
    before = session.config.stash.get(STATIC_SWEEP_BEFORE, None)
    if before is None:
        return
    files_before, directories_before = before
    files_after, directories_after = static_leak_gate.tree_snapshot(STATIC_TREES)
    appeared = sorted(files_after - files_before)
    static_leak_gate.remove_files(appeared)
    static_leak_gate.prune_new_empty_directories(directories_before, directories_after)
    if _is_xdist_worker(session.config):   # its own tree, which the controller cannot see: it reports for this one
        session.config.workeroutput[STATIC_SWEEP_OUTPUT] = appeared
        return
    appeared += session.config.stash.get(STATIC_SWEEP_WORKERS, [])
    session.config.stash[STATIC_SWEEP_APPEARED] = appeared
    if appeared and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    """A worker with a static tree of its own has finished: keep what its sweep found for the controller's."""
    found = getattr(node, 'workeroutput', {}).get(STATIC_SWEEP_OUTPUT, [])
    node.config.stash.setdefault(STATIC_SWEEP_WORKERS, []).extend(found)


def pytest_terminal_summary(terminalreporter):
    appeared = terminalreporter.config.stash.get(STATIC_SWEEP_APPEARED, None)
    if appeared:
        terminalreporter.section('files left in the static tree', sep='=', red=True)
        terminalreporter.line(
            f'{len(appeared)} file(s) appeared under {", ".join(STATIC_TREES)} during '
            'this run without any test being blamed for them (a write that did not '
            'go through Python, or one made outside a test). They are deleted now. '
            'Find the writer with PYFEDI_WATCH_STATIC=1, serially:')
        for path in appeared:
            terminalreporter.line(f'  {path}')


def pytest_configure(config):
    """Plain `-n N` groups tests by worker_group, not just run_tests.sh.

    xdist turns `-n` without `--dist` into `--dist load`, which would spread the shared-static modules over several
    workers that delete each other's files. A `--dist` the caller named is left alone.

    A worker takes its own copy of app/static here, before it has a session, where the run can give it one, and
    collects no garbage once its tests are done (tests/worker_exit.py).
    """
    if _is_xdist_worker(config):
        config.pluginmanager.register(worker_exit.QuietExit(), 'worker-exit')
    if _is_xdist_worker(config) and private_static.enabled():
        private_static.mount_private_copy(os.path.join(REPO_ROOT, 'app/static'))
    named = any(argument == '-d' or argument.startswith('--dist')
                for argument in config.invocation_params.args)
    if named:
        return
    if getattr(config.option, 'dist', 'no') == 'load':
        config.option.dist = 'loadgroup'


def module_group(nodeid):
    """The test's module: what tests/sharding.py deals out, since two machines never share a static tree."""
    return nodeid.split('@', 1)[0].split('::', 1)[0]


def worker_group(nodeid):
    """Which worker group a test runs in: its module's, or the shared-static modules' one.

    A group runs on one worker, so a module's class- and module-scoped fixtures are built once, as `--dist loadfile`
    gives. The static-touching modules, which loadfile cannot put together, share a group of their own unless each
    worker has its own static tree (tests/private_static.py)."""
    module = module_group(nodeid)
    return SHARED_STATIC_GROUP if not private_static.enabled() and touches_shared_static(module) else module


class WorkerGroupScheduling(LoadScopeScheduling):
    """`--dist loadgroup`, grouped by worker_group, read off the node id itself.

    xdist's own loadgroup tags each node id with its group by assigning `item._nodeid`, but pytest 9.2 builds
    `nodeid` from `item._id`, so the tag never appears and every test would be scheduled on its own.
    """

    def _split_scope(self, nodeid):
        return worker_group(nodeid)


def pytest_xdist_make_scheduler(config, log):
    if config.getvalue('dist') == 'loadgroup':
        return WorkerGroupScheduling(config, log)
    return None


@pytest.fixture
def oauth_providers_configured(monkeypatch):
    """Google, Mastodon and Discord login reachable, as on a server that configured them: a test that answers for the
    provider itself (patching app.auth.oauth_util) asks for this. Unconfigured, their routes are 404s
    (app.auth.routes.oauth_provider; tests/test_social_login_unconfigured.py)."""
    monkeypatch.setattr('app.auth.routes.provider_configured', lambda name: True)


@pytest.fixture
def lemmy_v4(app, api_baseline, monkeypatch):
    """A person signed in to Lemmy 1.0's /api/v4 (tests/lemmy_v4_client.py)."""
    return lemmy_v4_client.signed_in(app, api_baseline, monkeypatch)
