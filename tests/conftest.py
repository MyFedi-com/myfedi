import importlib
import json
import os
import re
import socket
import sys
import time

# --- Reserved names are not known, at once -----------------------------------
#
# The suite's hosts are under .test, .example and .invalid, which no resolver may answer (RFC 2606, RFC 6761 §6.2,
# §6.5). Code under test resolves some of them (is_invalid_get_request_uri's private-address check), and a healthy
# resolver says "not known" at once; the remote test host's took 20s to give up, and a full run four times as long.
# The suite answers these names itself, as a resolver should. It replaces socket.getaddrinfo HERE, at import, so a
# test module that keeps the function it found (a `_REAL_GETADDRINFO` for its own fake) keeps this one.
_RESOLVER_GETADDRINFO = socket.getaddrinfo
_RESERVED_NAMES = ('.test', '.example', '.invalid')


def _getaddrinfo_knowing_reserved_names(host, *args, **kwargs):
    name = host.decode('ascii', 'replace') if isinstance(host, bytes) else host
    if isinstance(name, str) and name.rstrip('.').lower().endswith(_RESERVED_NAMES):
        raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')
    return _RESOLVER_GETADDRINFO(host, *args, **kwargs)


socket.getaddrinfo = _getaddrinfo_knowing_reserved_names

# --- One database and one pair of Redis dbs per xdist worker -----------------
#
# THIS BLOCK RUNS BEFORE `import app` BELOW, AND HAS TO. app/__init__.py builds
# the rate limiter (:99) and the Celery app from `Config` at IMPORT time, and
# config.py reads these variables at import time in turn, so rewriting them in a
# fixture would be too late for both.
#
# Everything the suite shares is process-global or server-global: the database
# (the db_session fixture DELETEs every row before each test), the three Redis
# key families that outlive it (votes_cast_*, honeypot:*, ban:*, deleted in the
# same fixture), and the sequences reset to 1 so fixtures can hardcode
# instance_id=1. Two workers against one database would wipe each other's rows
# mid-test, so each gets its own copy of it.
#
# `PYTEST_XDIST_WORKER` is 'gw0', 'gw1', ... in a worker process and absent in a
# serial run, where every name below keeps the value .env.test gives it.
XDIST_WORKER = os.environ.get('PYTEST_XDIST_WORKER')

# Redis ships with 16 databases. .env.test uses 0 (Celery) and 1 (cache), so
# worker n takes 2n+2 and 2n+3 -- seven workers before it runs out, which
# run_tests.sh refuses to exceed.
REDIS_DBS_PER_WORKER = 2
MAX_XDIST_WORKERS = 7


def worker_index(worker):
    """0 for 'gw0', 1 for 'gw1'. None for anything that is not a worker.

    A name with no number in it -- xdist calls the controller 'master' -- gets
    None rather than 0. Mapping it onto 0 would give it gw0's database, and
    `build_worker_database` DROPs the database it is about to build: the
    controller would have deleted a running worker's database underneath it.
    """
    if not worker:
        return None
    digits = ''.join(character for character in worker if character.isdigit())
    return int(digits) if digits else None


def worker_database_url(url, worker):
    """The worker's own copy of the test database.

    The name keeps its `_test` ending, because `is_disposable_database_url`
    below refuses to let the DELETE-everything teardown near a name that does
    not have one -- so it is `pyfedi_gw0_test`, not `pyfedi_test_gw0`.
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


# The database every worker's copy is made FROM: the one `run_tests.sh` has just
# run `flask db upgrade` against. None in a serial run, where there is nothing to
# copy.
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

# Import app before config. config.py does `import app.constants`, which starts
# loading the app package; app/__init__.py in turn does `from config import
# Config` before Config is defined if config.py is the entry point, causing a
# circular ImportError. Every other test module in this repo sidesteps this by
# importing something from app.* first (e.g. `from app.utils import ...`); do
# the same here so `from config import Config` below sees a fully-initialised
# config module. Imported for that side effect alone, without binding the name `app`, which the fixture below takes.
importlib.import_module('app')

# Fixtures more than one test module requests, by name rather than by import (tests/shared_fixtures/). Here, not in a
# conftest.py at the repository root: these modules import the app, which must come after the environment
# set up above.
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

    The db_session fixture truncates every table in this database after every
    test, so this check must not be defeatable by a name that merely contains
    "test" as a substring (e.g. "attestation", "contest_archive",
    "latest_snapshot", "posttest_analytics") or by a query string/fragment
    appended after the real name (e.g.
    "...pyfedi_prod?application_name=pytest_test", whose real database name
    is "pyfedi_prod"). The database name is the last "/"-separated path
    segment, with any trailing "?query" or "#fragment" stripped, and it must
    END WITH "_test" — a bare substring match is not enough.
    """
    if not url:
        return False
    stripped_url = re.split(r'[?#]', url, maxsplit=1)[0]
    segment = stripped_url.rsplit('/', 1)[-1]
    return segment.endswith('_test')


def build_worker_database(url, template_url):
    """Give this worker a database of its own, copied from the migrated one.

    `CREATE DATABASE ... TEMPLATE` is a file copy of a schema-only database and
    takes about a second, against the eight seconds `flask db upgrade` needs to
    replay ~269 migrations -- and the template is already migrated, because
    run_tests.sh upgrades it before pytest starts.

    Dropped and rebuilt every session rather than reused: a reused copy is one
    migration behind the moment anybody adds one, and the failure that follows
    reads as a broken test rather than a stale database.

    The advisory lock serializes the workers, which all arrive here at once, and
    every session on the template is closed before the copy: `CREATE DATABASE`
    refuses to copy a database anything else is connected to, and PostgreSQL says
    so as `source database "pyfedi_test" is being accessed by other users.
    DETAIL: There are 4 other sessions using the database.`

    Those sessions are strays -- an earlier run's connection that outlived the
    process that opened it, or a psql someone left open -- because nothing in a
    parallel run has any business on the template: every worker moves to its own
    copy before it opens a connection. This is the disposable container from
    compose.test.yaml, whose data lives in tmpfs, so closing them is cheap and
    the alternative is a suite that fails for a reason nobody can see. It still
    retries, because a stray can reconnect between the two statements.
    """
    from sqlalchemy import create_engine

    base, _, name = url.rpartition('/')
    template = template_url.rpartition('/')[2]
    # The one thing this function must never do. It drops the database it is
    # about to build, so being pointed at the template -- by a worker whose name
    # carried no number, or a url that failed to be rewritten -- would delete the
    # database every other worker is copying from, and take the run with it.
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
    # Flask-Limiter's init_app() copies RATELIMIT_ENABLED onto the shared
    # `limiter` every time create_app() runs, and config.py defaults it to True.
    # Without this, any test that builds its own app re-enables the limiter that
    # disable_rate_limiter switched off for the session, and later tests see 429.
    RATELIMIT_ENABLED = False
    # The limiter's onion buckets in memory. The onion store itself is a fakeredis (`onion_redis`), but the limits
    # library's Redis storage counts with Lua, which fakeredis has not got here (no lupa).
    RATELIMIT_STORAGE_OPTIONS = {**Config.RATELIMIT_STORAGE_OPTIONS, 'onion': 'memory://'}


@pytest.fixture(scope='session')
def app():
    """A Flask app bound to the test database.

    Skips rather than fails when TEST_DATABASE_URL is unset, so a bare checkout
    can still run the pure-function tests. Use ./scripts/run_tests.sh for the full suite.
    """
    if not TEST_DATABASE_URL:
        pytest.skip('TEST_DATABASE_URL is not set; run ./scripts/run_tests.sh instead')

    # The db_session fixture truncates every table. Refuse to point that at a
    # database whose name does not mark it as disposable.
    if not is_disposable_database_url(TEST_DATABASE_URL):
        pytest.fail(f'TEST_DATABASE_URL must name a disposable test database '
                    f'(name ending in "_test"), got {TEST_DATABASE_URL!r}')

    if TEMPLATE_DATABASE_URL:
        build_worker_database(TEST_DATABASE_URL, TEMPLATE_DATABASE_URL)

    from app import create_app
    application = create_app(TestConfig)

    # Written in the OLD key format, because config.py already puts old-format
    # keys (CELERY_BROKER_URL et al.) into celery.conf via
    # app/__init__.py:175's celery.conf.update(app.config). Celery's Settings
    # object picks its defaults layer from whichever format is dominant, then
    # refuses to mix: writing only the modern `task_always_eager` raises
    # celery.exceptions.ImproperlyConfigured("Cannot mix new setting names with
    # old setting names") on the first READ of the setting, at finalization,
    # not at the update() itself.
    #
    # The new-style spellings are here for readability only. detect_settings
    # explicitly tolerates a setting supplied under both names, and converts the
    # new name to the old one before storing it, so they are redundant rather
    # than load-bearing -- verified against Celery 5.3.6, where `changes` ends
    # up holding only CELERY_ALWAYS_EAGER and CELERY_EAGER_PROPAGATES_EXCEPTIONS.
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

    Some migrations seed rows (the default site_domain row, and from c8f4d2a6b9e1 the instance row it links to, made
    because a migrated database has no row 1 until `flask init-db`). Left in place, only whichever test runs first in a
    session saw them, and its `make_instance` then took id 2 or hit the unique domain index.
    """
    from app import db

    db.session.connection().exec_driver_sql(_teardown_sql(db))
    db.session.commit()


def _install_search_expressions(application):
    """Create sqlalchemy_searchable's SQL helpers in the test database.

    `make_searchable` (app/__init__.py:82) registers these as a `before_create`
    DDL listener, so a database built by `create_all` has them and a database
    built by MIGRATIONS does not -- and this one is built by migrations
    (`run_tests.sh` runs `flask db upgrade`). Without them every `.search()`
    call in the application raises

        psycopg2.errors.UndefinedFunction: function parse_websearch(unknown)
        does not exist

    which reads as a database fault rather than as a missing fixture. Installing
    them once per session is what production gets at create_all time; the
    statements are CREATE OR REPLACE, so running them against a database that
    already has them is a no-op. See fact 317.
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

    Uses db.metadata rather than pg_tables so alembic_version is left alone --
    wiping it would strand `flask db upgrade`.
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
    """Delete the Redis keys one test can leave for the next (db_session runs this before each test)."""
    # Three kinds of Redis state outlive the database, because truncating
    # tables does not touch Redis at all.
    #
    # The vote quota. votes_cast_today (app/models.py) reads
    # `votes_cast_{today}_{user_id}` from the SHARED test Redis and
    # Post.vote/PostReply.vote increment it, so the counters for the low user
    # ids climb across every run of the suite -- and once one passes VOTE_QUOTA
    # (240) every later vote by that id is a 429, in whichever test happens to
    # run next. Clearing them here keeps the suite's behaviour independent of
    # how often it has been run before.
    #
    # The honeypot's counter and the IP ban it writes. `/honey` (app/main/
    # routes.py) records each visit in `honeypot:{ip}` and, on the third within
    # 24 hours, writes `ban:{ip}` for FOUR WEEKS -- and every test client
    # shares one IP. Three honeypot tests in a file therefore banned the
    # address for every test that ran after them, in every file, with the
    # symptom being an unexplained 403 from an unrelated page.
    from app import redis_client
    if redis_client is not None:
        stale = []
        # and a two-factor secret waiting for its first code, kept by user id (app.shared.account), which a later test's
        # account of the same id found and confirmed against; and a sign-up's code, kept by address (R5)
        for pattern in ('votes_cast_*', 'honeypot:*', 'ban:*', 'gpodder_login_fail:*',   # gpodder's per address
                        'lemmy-totp-pending:*', 'signup-code:*', 'signup-sends:*',
                        'usage:*',    # the admin home's usage counts (app/usage_stats.py), recorded by every request
                        'emoji-relay-fetch:*',   # a relayed reaction's origin backing off, per relay and instance
                        'profile-links*', 'profile-update:*',   # a person's links checked, or profile sent, just now
                        'refreshing_*',   # an actor's refresh under way, per user, community and feed id
                        'gone-inbox:*'):   # an inbox that answered a delivery 410 Gone (app/activitypub/signature.py)
            stale.extend(redis_client.keys(pattern))
        if stale:
            redis_client.delete(*stale)


@pytest.fixture
def db_session(app, request):
    """Give each test a clean database (and a clean flask.g).

    Deletes every row rather than rolling back a nested transaction: the code
    under test calls db.session.commit() in several places, which a
    rollback-based fixture would have to fight.

    The `app` fixture pushes one app context for the whole test session (see
    above), so flask.g is not reset between tests the way it would be for
    separate requests -- anything a test stashes on g (g.site, g.user,
    g.admin_ids, ...) is otherwise still there for the next test. Combined
    with objects becoming genuinely detached once this fixture closes the
    session below, a leftover g.user/g.site from an earlier test raises
    DetachedInstanceError in a later one the moment code touches one of its
    attributes. Clearing g before each test removes that cross-test coupling.
    """
    from app import db
    from flask import g

    g.__dict__.clear()

    clear_stale_redis_keys()

    yield db.session

    db.session.rollback()

    # DELETE, not TRUNCATE. TRUNCATE allocates a fresh relfilenode for every
    # table it touches, so ~90 of them per test churn the catalog; measured at
    # 124ms per teardown, which is most of the suite's runtime. DELETE on
    # already-tiny tables touches no catalog and measures ~6ms. fsync,
    # synchronous_commit and full_page_writes are all off in the test container,
    # so durability is not what either one is paying for.
    #
    # session_replication_role = replica disables FK triggers for the duration
    # of the transaction, which is what TRUNCATE ... CASCADE was buying: with
    # the constraints live there is no single safe deletion order, because the
    # schema's foreign keys are not acyclic. SET LOCAL ends at the COMMIT below,
    # so the next test sees constraints enforced normally.
    #
    # session_replication_role is a SUPERUSER-context GUC, and that requirement
    # is load-bearing and satisfied here only by accident of the image's
    # defaults: compose.test.yaml sets POSTGRES_USER: pyfedi, which the official
    # Postgres image creates as the cluster superuser, and .env.test points both
    # URLs at that role. is_disposable_database_url() accepts any database whose
    # name ends _test, so pointing TEST_DATABASE_URL at an external one reached
    # with an ordinary role is a supported-looking path that fails every
    # db_session test here with:
    #   permission denied to set parameter "session_replication_role"
    # It fails loudly and immediately rather than silently leaving FKs
    # unenforced -- if the SET is refused the whole multi-statement string
    # errors -- but nothing else in the repo states the requirement.
    # tests/README.md's teardown section carries the same note.
    #
    # The setval sweep replaces RESTART IDENTITY. Tests depend on ids starting
    # at 1 (fixtures hardcode instance_id=1), so resetting is not optional.
    db.session.connection().exec_driver_sql(_teardown_sql(db))
    db.session.commit()
    # Resetting the sequences means the next test's rows reuse these same
    # primary keys. commit() alone leaves this scoped session's identity map
    # holding this test's now-stale objects at those keys; the next test's
    # fixture, constructing fresh rows at the same keys, then trips
    # "Identity map already had an identity for ... replacing it" and can
    # leave orphaned instances that raise DetachedInstanceError when something
    # still holds a reference to them. close() discards the session (and its
    # identity map) outright; the scoped_session transparently opens a new one
    # on next use, so every test starts from a truly clean slate.
    db.session.close()
    _fail_on_abandoned_transactions(db, request.node.nodeid)


def _fail_on_abandoned_transactions(db, nodeid: str) -> None:
    """Fail the test that left a connection idle inside a transaction, and end that connection.

    Each worker has a database of its own, and the test's own session is closed by now, so any other connection to it
    still in a transaction was abandoned: a session that outlived its app context, or an engine connection never
    closed. Postgres keeps such a transaction's locks, and the next test that changes the schema (a migration test's
    DROP TABLE) waits on them forever, past pytest-timeout, which cannot interrupt a blocked socket read."""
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

    A module may override `app` with an app of its own that pushes no context (test_post_slug). Pushing one only
    when none is active matters: Flask-SQLAlchemy scopes db.session to the active app context, so a new context
    over an active one would roll back a different session from the test's."""
    from contextlib import nullcontext

    from flask import has_app_context
    return nullcontext() if has_app_context() else application.app_context()


@pytest.fixture(autouse=True)
def _app_tests_leave_no_trace(request):
    """A test that uses the session `app` without `db_session` leaves no rows and no app.config change behind.

    Nothing else cleans up after such a test: db_session's teardown is what deletes rows, and the `app` fixture
    lives for the whole session, so a row (a site_domain, an instance) or a config value it leaves is read by
    whichever test runs next on that worker. Change config with monkeypatch.setitem, and add rows only under
    db_session.

    What it does not see:
    - Changed contents. It counts rows per table, so an UPDATE to a shared row (Site settings, a seeded row), or a
      DELETE matched by an INSERT, passes.
    - A change inside a mutable config value. The snapshot is a shallow `dict(app.config)`, compared by value at
      the top level only.
    - A change a module-, class- or session-scoped fixture makes. That fixture sets up before this one, so the
      change is already in the "before" snapshot and is never reported.
    - A test that requests `app` only through getfixturevalue: it is not in `request.fixturenames` when this runs
      (test_utils_fuzz_corpus checks its needs_app cases itself)."""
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
    """The Site row (id 1) that before_request (registered by the app factory)
    requires to populate g.site for every request except /inbox and /static/ --
    see make_site()'s docstring in tests/factories.py.

    Not autouse across the whole suite: several other tests (test_backfill_
    reply_visibility.py, test_process_microblog_announce.py, test_visibility_
    ingest.py, and the api_baseline fixture below) create their own Site row via
    make_site(), and a second row with id 1 would collide with theirs. Modules
    whose tests all issue requests through the app opt in with
    `pytestmark = pytest.mark.usefixtures('site')` instead.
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
    """A sister domain's row gets an instance actor key pair on insert (plan C3), and the suite inserts hundreds of
    them (two_domains' onion alone, in every test that uses it). At ~96ms a pair (tests/factories.py) that is tens of
    seconds of key material almost no test reads, so the hook takes the factories' pool of real pairs instead. Only
    app.models' name is replaced: RsaKeys itself, and every other caller of it, is untouched."""
    previous = app_models.RsaKeys
    app_models.RsaKeys = _PooledRsaKeys
    yield previous   # the class it replaced, for the test that the hook's production path binds the real one
    app_models.RsaKeys = previous


@pytest.fixture(scope='session', autouse=True)
def disable_rate_limiter():
    """Turn Flask-Limiter off for the suite. It counts across RUNS, not tests.

    `limiter`'s storage is the test Redis (`CACHE_REDIS_URL`, db 1), and the
    test Redis is only destroyed by `./scripts/run_tests.sh --down`. Its counters carry
    a one-day TTL. So a route with a real limit -- /auth/login is "30 per day;
    10 per 5 minutes" -- accumulates hits from every run of the suite on the
    same day, and once a bucket passes 30 the route starts returning
    "429 - Too Many Requests" to every subsequent run until the TTL expires.

    That is not hypothetical and it is not a flake in the ordinary sense: at
    commit a144f5ed, with no change to app/ or tests/, the eight
    TestLoginRouteEndToEnd tests in tests/test_redirect_targets.py failed
    exactly this way -- the bucket for 198.51.100.201 held 37 with 82,896
    seconds still to run, and the response body was the 25 bytes of
    "\\n429 - Too Many Requests\\n". A green suite in the morning and a red one
    in the afternoon, from developing on it.

    tests/test_redirect_targets.py already knew about this and tried to dodge it
    by giving each request its own REMOTE_ADDR (`from_a_fresh_ip`). That only
    spreads the accumulation over a handful of fixed addresses; it delays the
    problem by a few dozen runs rather than removing it, which is what happened
    here. The counter, not the address, is the shared state.

    `limiter.enabled` is Flask-Limiter's own switch, so this suppresses the
    limit the way the library intends rather than by patching anything. Nothing
    in the suite asserts rate-limiting behaviour (no test expects a 429), so
    nothing loses coverage; tests/test_client_ip.py exercises the limiter's KEY
    FUNCTION directly, which is unaffected by `enabled`.

    Restored afterwards so the flag does not leak out of the session.
    """
    from app import limiter
    previous = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = previous


@pytest.fixture(scope='session', autouse=True)
def block_outbound_http():
    """Block outbound HTTPX. Nothing else.

    SCOPE, precisely: respx patches httpx's transports and nothing else, so this
    fixture covers exactly the traffic that goes through httpx -- which is all of
    app/activitypub/ and everything else built on app.utils.get_request /
    post_request. A request no http_mock route matched raises instead of leaving
    the process.

    NOT YET BLOCKED -- three transports in app/ bypass httpx entirely and DO
    reach the real internet under this harness. Verified by probe, not inferred:

    - urllib -- app/nntp/server.py fetched images with it until R162's residue
      routed that fetch through get_request; no app/ code uses it now.
    - botocore/urllib3 (boto3) -- ten app modules use it (app/cli.py,
      app/email.py, app/admin/util.py, app/community/util.py, app/utils.py,
      app/activitypub/util.py, app/main/routes.py, app/shared/post.py,
      app/shared/tasks/maintenance.py, app/shared/upload.py). A probe made a
      real S3 call. The `s3_bucket` fixture covers this, but it is
      function-scoped and opt-in: a test that drives S3 code WITHOUT requesting
      `s3_bucket` calls real AWS.
    - smtplib -- app/email.py:164-166 opens smtplib.SMTP/SMTP_SSL directly.
      TestConfig's MAIL_SUPPRESS_SEND governs Flask-Mail, not this code path.
    - pyld/requests -- found by coverage-inbox-gate. pyld's default JSON-LD
      document loader (`_default_document_loader = requests_document_loader()`,
      pyld/jsonld.py:6547) reaches the network through `requests`, which respx
      never touches. LD-signature verification (`jsonld.normalize`) resolves
      `@context` URLs through this loader, so a test exercising that path
      reaches the real internet in this fixture's presence, silently, unless
      it arranges its own isolation. See `no_network_ld_signing` in
      tests/test_inbox_gate_signatures.py for the worked example: a static
      `jsonld.set_document_loader` override serving frozen local copies of
      the two `@context` documents that path needs, plus a `requests.get`
      trip-wire that fails loudly if the static loader is ever bypassed.

    So if you are writing the harness for app/nntp/, for an S3-using module,
    for app/email.py, or for anything that calls jsonld.normalize, you must
    arrange your own isolation (monkeypatch the urlopen/smtplib name in the
    module under test; request `s3_bucket` for boto3 code; install a static
    document loader per no_network_ld_signing for pyld). Do not assume this
    fixture has you covered. Closing the gap properly means a socket-level
    block, which is a design change nobody has ruled on.

    This became load-bearing when Celery went eager. Before that, outbound
    federation went through .delay() and sat in a broker with no worker, so it
    never left the process. Now .delay() runs inline, so app/activitypub/
    signature.py's post_request really does attempt the POST -- and against
    non-resolving test domains that cost ~37s per federating test in real
    timeouts, on top of making the suite depend on DNS and egress.

    An empty respx router raises on any unmatched request instead, which
    post_request records as an ActivityPubLog failure exactly as it would a
    real one -- same code path, no network. assert_all_called=False because
    this router deliberately registers nothing.

    Precedence runs the other way round from what you might expect: respx
    consults routers in REGISTRATION order, so this session-scoped one is
    routers[0] and is asked first, with http_mock second. The arrangement is
    safe only because this router registers ZERO routes -- it can never match,
    so every request falls through to http_mock. Do NOT add a route here, not
    even a catch-all that logs: it would silently take precedence over every
    http_mock route in the suite.

    A test that wants to observe a transport error should register a route with
    side_effect=httpx.ConnectError(...) rather than reach for a real failed
    connection.
    """
    with respx.mock(assert_all_called=False):
        yield


@pytest.fixture
def http_mock():
    """A respx router intercepting all outbound httpx traffic.

    assert_all_called=True means a test that registers a route it never exercises
    fails, rather than passing while silently testing less than it claims.
    """
    with respx.mock(assert_all_called=True) as router:
        yield router


@pytest.fixture
def federation_peer(http_mock):
    """Serve webfinger and actor responses for a remote handle.

    Returns a callable: federation_peer('wakko@mastodon.example') -> actor dict.

    The domain must not end in '.local' -- get_request() rejects those via
    is_invalid_get_request_uri() before respx ever sees the request.

    The payload shape follows docs/activitypub_examples/users.md rather than being
    invented, so a test passing here means the code handles what real servers send.

    By default this registers only webfinger and actor -- resolving an actor is
    the common case, and most callers never assert on delivery. A route
    registered here but never called is a hard failure under http_mock's
    assert_all_called=True, so leaving inbox out by default avoids handing
    every future test a foot-gun for the common case.

    Pass include_inbox=True to also register a POST route for the actor's
    inbox, for any test that asserts an activity was actually delivered.

    IMPORTANT -- forgetting include_inbox does NOT fail loudly. Since eager
    Celery landed, delivery runs inline: task_selector calls .delay(), which
    executes in-process, and send_post_request in turn calls
    post_request.delay(), which also executes in-process. But
    app.activitypub.signature.post_request wraps the send in `except
    Exception`, recording the failure as an ActivityPubLog row rather than
    propagating it -- so whatever went wrong is swallowed and the test still
    passes.

    A test that means to prove delivery must therefore pass include_inbox=True
    AND build its sending actor with make_user(..., with_keys=True). Signing
    dereferences the sender's private key, so a keyless sender dies before any
    HTTP request is attempted and the inbox route is never called; the symptom
    is an opaque "RESPX: some routes were not called!" at teardown. Asserting
    on the ActivityPubLog row works too, and distinguishes a failed send from
    no send at all. See test_delivery_can_be_proved_when_the_sender_has_keys.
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
    """A remote actor with a real keypair, resolvable without an actor fetch.

    For any test that must send a REAL HTTP-signed request through the test
    client (see tests/factories.py's signed_inbox_post): with_keys=True gives
    it a private key to sign with, and ap_fetched_at is stamped for the same
    reason resolvable_remote_author's docstring gives above --
    find_actor_or_create_cached would otherwise call schedule_actor_refresh,
    which fires a real actor fetch inline under eager Celery.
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
    r"""Patch get_redis_connection so app code reaches a fakeredis instance.

    What matters is WHERE THE NAME IS BOUND, not when it is called. `from
    app.utils import get_redis_connection` creates a NEW name in the importing
    module, bound to the function object at import time; monkeypatching
    `app.utils.get_redis_connection` rebinds only the attribute on app.utils and
    leaves every such copy pointing at the original. So each binding site has to
    be patched separately, and this fixture patches all four that exist today:
    app.utils itself, plus app.main.routes (:42, used at :712), app.cli (:45,
    used at :2092) and app.activitypub.routes (:38, used at :47).

    Before this was fixed, a test covering app/main/routes.py:712 went green
    while talking to the REAL, shared, never-truncated test Redis in the compose
    stack. If you add a fifth `from app.utils import get_redis_connection`
    anywhere in app/, add it to the list below or you will get that silently.

    Also covered, as of the coverage-utils-feed sub-project: `app.redis_client`,
    the module-level global in app/__init__.py assigned by create_app(). Every
    one of the ~14 `from app import redis_client` sites (`grep -rn 'from app
    import.*redis_client' app/`) does that import INSIDE a function body, not at
    module level -- unlike get_redis_connection's four bindings above, which are
    bound once at import time. Because the import is re-executed on every call,
    monkeypatching the single attribute `app.redis_client` is enough to redirect
    all ~14 call sites to this fixture's fakeredis instance; there is no second
    binding problem to solve here. Verified for get_deduped_post_ids
    (app/utils.py:3798-3968), which both checks a cached result and, for an
    authenticated caller, writes one back with a 24-hour TTL -- see
    tests/test_factories_feed.py's Redis-policy tests, which show the real test
    Redis (CACHE_REDIS_URL db 1, the one thing `--down` would otherwise be needed
    to clear) does not grow across repeated runs while this fixture is active.

    Still NOT covered: the rate limiter and Celery app, built from Config at
    import time.

    CAVEAT (sub-project 5a): this fixture's `fakeredis.FakeRedis` instance
    cannot serve a redis-py lock in this environment. fakeredis
    (requirements-test.txt, unpinned; observed as 2.37.1 in this
    environment), with no `lupa` installed, implements no Lua
    scripting at all -- not EVAL, not EVALSHA. `redis.lock.Lock.acquire()`
    needs none (plain SET NX PX) and succeeds, but `Lock.release()` calls a
    Lua script via EVALSHA and raises
    `redis.exceptions.ResponseError: unknown command 'evalsha'` on
    `__exit__`, every time, for any `with redis_client.lock(...):` block
    (there are 34 such call sites under app/, per
    `grep -rn 'redis_client\.lock(' app/`). Do not chase this by changing
    this fixture -- it patches the right attribute; the fakeredis version
    just can't back a lock's release. Use a narrow local double instead,
    e.g. one whose `.lock(...)` returns `contextlib.nullcontext()`; see
    `_RedisLockOnlyDouble` / `redis_lock_only_double` in
    tests/test_inbox_dispatch_votes.py and "The fakeredis lock limitation"
    in tests/README.md.
    """
    server = fakeredis.FakeRedis(decode_responses=True)
    for module in ('app.utils', 'app.main.routes', 'app.cli', 'app.activitypub.routes'):
        monkeypatch.setattr(f'{module}.get_redis_connection', lambda *args, **kwargs: server)
    monkeypatch.setattr('app.redis_client', server)
    monkeypatch.setattr('app.state_redis_client', server)   # STATE_REDIS_URL: bans, honeypot hits
    return server


class _TimeWithoutSleep:
    """The `time` module as app code sees it under test: every attribute is looked
    up on the real module at call time, so a test that patches `time.time` or
    `time.monotonic` still reaches app code, but `sleep` returns at once."""

    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(*args, **kwargs):
        return None


def _no_sleep(*args, **kwargs):
    return None


@pytest.fixture(autouse=True)
def _usage_window_just_warmed(monkeypatch):
    """keep_window_warm counts as just run in every test (tests/test_usage_stats_warming_pinned.py).

    It runs on any request that records a visit, at most every WARM_EVERY_SECONDS per process, by a module-level
    clock: unpinned, it fired in whichever test a worker reached once that much time had passed, and a test whose
    Redis double had no `touch` failed then and only then. tests/test_usage_stats.py unpins it where it is the
    subject."""
    monkeypatch.setattr(usage_stats, '_last_warmed', usage_stats.time.monotonic())


@pytest.fixture(autouse=True)
def _no_real_sleeping_in_app(monkeypatch):
    """No test waits out a retry delay in app code (tests/test_no_real_sleeping.py).

    `get_request` retries after `sleep(random.randint(3, 10))` and the ActivityPub
    fetch helpers after `time.sleep(3)`; while this was opt-in, every "server never
    answers" test outside the opted-in files waited 7-17 real seconds. Found from
    the loaded modules, so a new `from time import sleep` or `import time` under
    app/ is covered without a list to keep. Only app code is touched: the real
    `time` module still sleeps, so library polling is unchanged. A test that wants
    to see a sleep patches it itself, which replaces this patch for that test.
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

    App code writes media relative to the working directory, so what a test
    provokes lands here instead of in the checkout's served tree, and a
    before/after walk of `app/static` sees only those files. Walking the real
    tree (~9,500 files through the container's bind mount) cost about a second
    per walk -- two per fetch -- which made the media tests 2 to 15 seconds
    each. A module opts in with
    `pytestmark = pytest.mark.usefixtures('private_static_tree')`; a test that
    reads a repo file must then name it by its module's `__file__`.
    """
    for directory in ('media/posts', 'tmp'):
        (tmp_path / 'app' / 'static' / directory).mkdir(parents=True)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def no_real_sleeping(monkeypatch):
    """Neutralise both sleep call sites the ActivityPub fetch helpers reach.

    Two patches, not one. `time.sleep` covers callers that reach the module
    attribute; `app.utils.sleep` covers app/utils.py's `from time import
    sleep` binding, which was resolved at import and does not see a patch to
    the module attribute. A test file that patches only one still waits the
    real seconds through the other.

    Not autouse: it is opted into per module with
    `pytestmark = pytest.mark.usefixtures('no_real_sleeping')`, so a test
    elsewhere that genuinely wants to observe a delay is not silently
    stripped of it.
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
    """The populated-dev-database baseline that app/api/alpha/utils/*.py tests assume.

    tests/test_api_*.py were written against a developer's seeded dev database:
    they do `Site.query.get(1)`, `User.query.get(1)`, and expect real Community/
    Post/PostReply rows and pre-existing subscriptions to already be there. This
    fixture recreates that minimal world from scratch (db_session truncates
    everything after every test, so it runs fresh each time). It returns a
    SimpleNamespace of the rows it created; access them as e.g.
    ``api_baseline.user1.id``.

    Guarantees, once this fixture has run:

    - Instance id 1 (``.instance_local``): the local instance, domain ==
      SERVER_NAME.
    - Instance id 2 (``.instance_remote``): a remote instance.
    - Site id 1 (``.site``).
    - User id 1 (``.user1``): local (ap_id is None), verified, unbanned,
      undeleted -- ``authorise_api_user`` accepts it, and ``encode_jwt_token()``
      works. Its ``password_updated_at`` is pinned to the past (2000-01-01)
      so a JWT minted the same wall-clock second as fixture setup is never
      mistaken by ``authorise_api_user`` for predating a password change
      (comparing whole-second ``iat`` against a sub-second-precision
      timestamp is otherwise a real, if rare, race).
    - User id 2 (``.user2``): local. Member of community2 (so a
      CommunityMember query excluding user1 finds a community user1 has NOT
      joined -- the "NotSubscribed" case). Also the target of a pre-existing
      NOTIF_USER subscription from user1 (the "already subscribed" case).
    - User id 3 (``.user3``): local, unbanned, no relationship to user1 yet
      -- the target used by "subscribe to a new person" flows, so that flow
      never lands on user1 subscribing to themselves.
    - User id 4 (``.user4``): local, unbanned, no NOTIF_USER subscription
      from user1 -- and blocks user1 (UserBlock blocker_id=user4,
      blocked_id=user1), the "someone has blocked me" case. Kept as a
      separate user from user3 deliberately: user3 is the sole candidate an
      unqualified "any unbanned, not-yet-subscribed, non-self user" query
      resolves to, and that query is exactly what the "normal add/remove"
      flow uses. Giving user4 the block relationship instead of user3 means
      that flow's target is unaffected by this fixture's block seeding.
    - ``.banned_user``: banned=True, for negative-path assertions.
    - Three non-banned REMOTE communities (ap_id is not None, so
      ``community_view``'s ``name@ap_domain`` string lookup works):
      ``.community1`` (post_count=10, the highest of any instance_id != 1
      community, so ``order_by(desc(Community.post_count))`` deterministically
      picks it), ``.community2`` (post_count=2), ``.community3``
      (post_count=1, not pre-subscribed, but user1 is CommunityBan'd from it
      -- the "banned from this community" negative path).
    - ``.banned_community``: banned=True, post_count=0 (so it never wins the
      post_count ordering above despite matching instance_id != 1).
    - CommunityMember: user1 is a member of community1 (Subscribed); user2
      is a member of community2 (NotSubscribed, from user1's POV).
    - Posts in community1, authored by user2: ``.post1`` (plain, published,
      untouched -- the "normal add/remove" target), ``.post2`` (published,
      already has a NOTIF_POST subscription from user1 -- the "already
      subscribed" target).
    - PostReply on post1, authored by user2: ``.reply1`` (plain, undeleted).
    - Pre-existing NotificationSubscription rows for user1: community2
      (NOTIF_COMMUNITY), post2 (NOTIF_POST), user2 (NOTIF_USER).
    - Every local user shows their community posts and comments on their
      profile (``profile_community_posts``, ``profile_comments``).
    - CommunityBan: user1 banned from community3 (deliberately not
      community1/2, so it does not interfere with the membership/subscription
      rows above).

    Deliberately NOT seeded:

    - Any deleted Post or PostReply. Several tests have an `if post:` /
      `if reply:` guarded block for "act on deleted content" that expects an
      exception. That holds for the *_subscribe endpoints (subscribe_post /
      subscribe_reply explicitly query `deleted=False` and raise when nothing
      matches) but not for the *_save (bookmark) endpoints -- bookmark_post /
      bookmark_reply never check `deleted` at all, so saving a bookmark on
      deleted content is accepted, not rejected. A single shared "the deleted
      post" would make that guard misfire for the bookmark tests (execute,
      then fail with "DID NOT RAISE"). Leaving no deleted rows in the shared
      baseline makes every one of these guarded blocks no-op consistently,
      which is what an unconditional `if:` guard is for.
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
    # The person listings these tests were written for show every post and comment: the baseline's people show
    # them on their profiles (spec 2026-11-26-profile-privacy; its defaults are tests/test_profile_privacy.py's)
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
    # `path` and `root_id` the way `new_reply` sets them for a top-level
    # comment (app/models.py:3095). Nothing else writes them, and
    # get_reply_list's depth-first branch iterates every row's path, so a
    # comment carrying NULL is a state the product cannot produce but a
    # fixture can (fact 561).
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


# ---------------------------------------------------------------------------
# Shared inbox-gate helpers
#
# These live here rather than in one of the tests/test_inbox_gate_*.py modules
# because all three of those modules need them. `no_network_ld_signing` was
# originally defined in tests/test_inbox_gate_signatures.py and imported from
# there by tests/test_inbox_gate_dispatch.py; a whole-branch review called that
# cross-file fixture import out, on the same reasoning that moved `signing_peer`
# here earlier in this sub-project. The two recipes below it were each written
# out two or three times across those modules; they had not drifted yet, which
# is the moment to converge them rather than after.
# ---------------------------------------------------------------------------

# The two JSON-LD context documents `LDSignature.normalized_hash` resolves via
# `pyld.jsonld.normalize` are frozen copies in app/activitypub/ld_contexts.py,
# and production's own `ld_document_loader` serves them and refuses any other
# url without touching the network -- so the fixture below records production's
# loader rather than keeping a separate test copy that could drift from it.


@pytest.fixture
def no_network_ld_signing(monkeypatch):
    """Makes `LDSignature.create_signature`/`verify_signature` resolve their
    two `@context` URLs from the frozen local copies above instead of the
    real internet, for the duration of one test, restoring whatever loader
    pyld had beforehand afterwards -- a `jsonld.set_document_loader` override,
    the same configuration point `app/main/routes.py:744`'s dead demo code
    already uses (there, to point pyld AT the network on purpose). This is
    NOT a patch of `LDSignature.verify_signature` or `HttpSignature.
    verify_request` -- neither forbidden name is touched, and the
    normalization/signature math both still run as production wrote them;
    only where the two context DOCUMENTS come from changes.

    Yields the list of URLs actually resolved through the static loader, so a
    test can assert it was genuinely exercised (`{activitystreams,
    security-v1}`, per the module docstring's "Verified to add no false
    confidence" section) rather than merely not having failed.

    Also monkeypatches `requests.get` to raise `AssertionError` if called at
    all -- `pyld.documentloader.requests.requests_document_loader`'s inner
    loader (pyld's DEFAULT, unpatched here) is the only place in this
    dependency chain that reaches the network, and it does so with exactly
    that call (confirmed by reading its source). With the static loader
    installed it should never run, so this is a hard failure if it somehow
    does, rather than a silent real network request passing unnoticed.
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
    open across every request a test makes. So without this, a test's second client is answered as whoever the first
    request was, anonymous included (fact 666). Call it whenever a test changes caller.
    """
    from flask import g
    g.pop('_login_user', None)


def unsigned_but_precheck_clean_headers(body_bytes: bytes) -> dict:
    """Digest and Date headers for a hand-built request carrying NO Signature
    header, which still clears `HttpSignature.precheck`.

    Computed the same way `tests.factories.signed_inbox_post` computes them
    internally, so a test that wants to reach a branch sitting AFTER precheck
    but BEFORE (or independent of) `HttpSignature.verify_request` is not
    refused early for an unrelated reason. Every inbox-gate module needs this;
    it was written out three times before being converged here.
    """
    from app.activitypub.signature import HttpSignature
    return {'Digest': HttpSignature.calculate_digest(body_bytes), 'Date': http_date()}


def ld_signed_body(actor, *, signing_key=None, **fields) -> bytes:
    """A JSON-encoded activity body carrying an LD signature, ready to POST.

    `LDSignature.create_signature` is production's own signer, the counterpart
    of the `verify_signature` the gate runs; nothing here is faked. The key id
    is always `actor`'s (`<ap_profile_id>#main-key`), because that is what the
    gate resolves the actor from -- but `signing_key` may be a DIFFERENT
    private key, which is how a test produces a signature that genuinely fails
    against `actor.public_key` rather than one hand-corrupted into failing.
    Defaults to `actor.private_key`, i.e. a signature that genuinely verifies.

    Requires the `no_network_ld_signing` fixture to be active: signing
    normalizes the document with `pyld`, which resolves the two `@context`
    URLs over the real internet unless that fixture's static loader is
    installed.
    """
    from app.activitypub.signature import LDSignature, default_context
    from tests.factories import inbox_activity
    activity = inbox_activity(actor, **fields)
    activity['@context'] = default_context()
    activity['signature'] = LDSignature.create_signature(
        activity, signing_key if signing_key is not None else actor.private_key,
        f'{actor.ap_profile_id}#main-key')
    return json.dumps(activity).encode('utf8')


# --- Which worker gets which test -------------------------------------------

SHARED_STATIC_GROUP = 'shared-static'

# Modules that reach the shared static tree THROUGH APP CODE, naming no path of
# their own -- an upload route, `make_image_sizes`, a community's icon being
# fetched. Reading the sources finds the VICTIMS of a collision (they name the
# directory because they assert on it) and misses every one of these, which are
# the causes: measured with PYFEDI_WATCH_STATIC=1 (see below) rather than
# guessed, after a parallel run failed with files vanishing mid-test
# (`FileNotFoundError: 'app/static/media/logo_SBQ2i.png'`) and files appearing
# that the test had not written.
#
# A superset is safe -- a module in this group costs a little parallelism and
# nothing else -- so a module measured under a concurrent write it did not make
# is left in rather than argued about.
SHARED_STATIC_MODULES = frozenset({
    'tests/test_allowlist_html.py',
    'tests/test_ap_moderation.py',
    'tests/test_community_lifecycle.py',
    'tests/test_shared_user_bans.py',
    'tests/test_utils_context_globals.py',
})

_SHARED_STATIC_MODULES = {}


def touches_shared_static(path):
    """True if this test module names `app/static/` -- media, tmp or posts.

    Those are one directory each for the whole container, whatever else a worker
    gets of its own, and the tests in them are not independent: one file writes
    an upload and another asserts the directory holds none
    (`test_admin_upload_forms.py` against `test_admin_federation.py`, the pair
    that produced fact 650). Run on different workers they would see each
    other's files, so every module that names one goes to the same worker.

    Two ways in: the module names the directory, which is how the ones that
    ASSERT on it are found and needs nobody to remember to add them; or it is
    listed in SHARED_STATIC_MODULES above, which is how the ones that write there
    through app code are found, because those name nothing.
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


# A measurement mode, off unless asked for. `PYFEDI_WATCH_STATIC=1` makes every
# test report each file it added to or removed from the shared static tree,
# measured by walking the tree before setup and again after teardown -- so a
# fixture's teardown counts, and so does a write that does not go through
# Python, which the leak gate below cannot see. It is how SHARED_STATIC_MODULES
# above was arrived at: a test that reaches that tree THROUGH APP CODE names no
# path of its own, so reading the sources finds the victims of a collision and
# not the causes. Serial only: under xdist another worker's write lands in
# whichever test happens to be running here. Re-measure with:
#
#   podman-compose -f compose.test.yaml exec -T -e PYFEDI_WATCH_STATIC=1 \
#       test-runner pytest tests/ -q -p no:xdist
#   podman-compose -f compose.test.yaml exec -T test-runner \
#       cut -f2 /tmp/static_touchers.txt | cut -d: -f1 | sort -u
#
# Each line is `+` or `-`, the test's node id and the path, tab-separated.
WATCH_STATIC = os.environ.get('PYFEDI_WATCH_STATIC') == '1'
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Absolute, because `private_static_tree` changes the working directory: a
# relative walk taken inside such a test would see the scratch tree instead.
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


# --- A test leaves nothing behind in the static tree --------------------------
#
# App code writes uploads, image sizes and exports into STATIC_TREES by relative
# path, so a test that provokes one writes into the checkout's served tree, and
# before this gate nothing removed what it left: the tree reached about 19,500
# files. Now, after a test's teardown -- its own fixtures' finalizers included,
# and those of any module- or session-scoped fixture that finishes with it -- any
# file it CREATED there and did not remove fails it with a teardown error naming
# the paths, and is deleted so the next test does not inherit it.
#
# HOW IT ATTRIBUTES. Not by walking the tree. tests/static_leak_gate.py's
# tracker is a CPython audit hook, so it records each file as the process that
# creates it opens it (or renames, links or symlinks it into place), and only if
# the path did not exist a moment before. That matters twice:
#
# - Under xdist every worker is its own process with its own tracker, so a test
#   is only ever blamed for files ITS process created. A before/after walk on
#   one worker would see another worker's file appear mid-test -- one written
#   by a module NOT in SHARED_STATIC_GROUP, through app code -- blame the wrong
#   test, and then delete the file out from under the test that is using it,
#   which is the very collision the grouping above exists to prevent. So the
#   gate runs on every test, on every worker, and in a serial run alike.
# - Its cost does not grow with the tree. A walk of the ~108,000 entries a
#   neglected checkout held is seconds through the bind mount; twice per test
#   that would have been hours. The hook's cost is one dict lookup per audited
#   event, and a few syscalls for each write that lands under STATIC_TREES.
#   Measured 2026-10-14: about 0.1 microseconds per audited event, and about
#   1,050 events per test (mostly `builtins.id`), so about 0.1 ms per test --
#   some 0.1% of the suite, below the run-to-run noise of a 6,900-test A/B
#   (1151s with the gate, 1270s without).
#
# WHAT IT CANNOT SEE: a write that never goes through Python's open/os calls --
# a C library writing on its own, or a subprocess. None in app/ does today, and
# the session sweep below catches one if it appears: the controller walks the
# tree at session start and again after every worker has finished, and a file
# that appeared in between fails the run and is listed and deleted. That sweep
# cannot say which test wrote the file; `PYFEDI_WATCH_STATIC=1` above can, run
# serially. Its two walks cost about a second each on a tree of 20,000 files in
# 48,000 directories, and nothing on a clean one: once per run, not per test.
# It also removes the directories the run created and left empty
# (`ensure_directory_exists` makes `posts/ab/cd` for every upload): those are
# not a failure, since app code makes them in normal use, but they are debris,
# and the controller is the one place nothing is still writing into them.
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
    """Outermost, so every other teardown -- fixtures, wrappers -- has run."""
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
    """Plain `-n N` honours the grouping below, not just run_tests.sh.

    xdist turns `-n` without `--dist` into `--dist load`, which ignores every
    `xdist_group` mark, so the shared-static modules (test_utils_security.py,
    test_admin_federation.py, the upload modules) ran on several workers at once
    and saw -- and deleted -- each other's files under app/static. A `--dist`
    the caller named is left alone. `loadgroup` is scheduled by
    WorkerGroupScheduling below, in this process; a worker only runs what it is sent.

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

    xdist's own loadgroup reads `xdist_group` marks and tags each node id with its group by assigning `item._nodeid`;
    pytest 9.2 builds `nodeid` from `item._id` instead, so the tag never appears and every test was scheduled on its
    own: `test_admin_site_profile.py` and `test_file_delete_from_disk.py` ran on several workers at once and deleted
    each other's files under app/static. Grouping here needs nothing carried on the node id."""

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
