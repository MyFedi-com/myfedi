"""The notification stamp, `notification.local_only`: whether a notification names something on a local-only domain.

The rule lives in Python (`app.local_only.notification_stamps`), which the `after_flush` hook calls for each
notification a flush adds, or whose link, targets or author it changes. Migration c6e2a8f4b1d9 keeps a frozen SQL copy
of it only for its backfill, and drops that copy once the backfill is done, so nothing in the database depends on the
`notification` table: `flask init-db`'s drop_all and create_all work on a migrated database, and a database built by
create_all stamps as a migrated one does.
"""
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

import app.cli as cli
import app.hidden_routes as hidden_routes
from app import db
import app.local_only as local_only
from app.models import Conversation, Instance, Notification, SiteDomain, User
from app.storefront import domain_for_host
from app.utils import patch_db_session
from tests.factories import make_local_feed, make_post_reply
from tests.test_local_only_actors_hidden import ONION_ART, ONION_BOB
from tests.test_onion_hidden_on_clearnet import MIGRATION, queries_in, stamped_notice
from tests.test_per_domain_ap_routes import onion_proxy
from tests.two_domains import FIRST, ONION

pytestmark = pytest.mark.usefixtures('site')

HELPERS = ('notification_names_local_only', 'notification_local_only_user', 'notification_local_only_community',
           'notification_target_id')


def test_nothing_in_the_migrated_database_depends_on_the_notification_table():
    """A function that takes the `notification` row type makes Postgres refuse `DROP TABLE notification`, and so `flask
    init-db`.
    """
    dependants = db.session.execute(text(
        "SELECT p.oid::regprocedure::text FROM pg_depend d JOIN pg_proc p ON p.oid = d.objid "
        "JOIN pg_type t ON t.oid = d.refobjid WHERE d.classid = 'pg_proc'::regclass AND t.typname = 'notification'"
    )).scalars().all()
    left = db.session.execute(text('SELECT proname FROM pg_proc WHERE proname = ANY(:names)'),
                              {'names': list(HELPERS)}).scalars().all()
    assert (dependants, left) == ([], [])


def test_init_dbs_rebuild_works_on_a_migrated_database_and_stamps_as_it_does(app):
    """init-db's drop_all and create_all, on the real (migrated) test database, in a transaction that is rolled back.
    The rebuilt schema has the partial index the counts read, and with a local-only domain a new notification is stamped
    by the hook, with no database function.
    """
    db.session.commit()
    db.session.close()   # nothing of this session may hold a lock the drop waits for
    with db.engine.connect() as connection:
        transaction = connection.begin()
        try:
            cli.rebuild_schema(connection)
            assert connection.execute(text(
                "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_notification_user_local_only'")).scalar() \
                == 'CREATE INDEX ix_notification_user_local_only ON public.notification USING btree (user_id) ' \
                   'WHERE local_only'
            session = Session(bind=connection, join_transaction_mode='create_savepoint')
            with patch_db_session(session):   # the storefront reads its domains through db.session
                first, hidden = Instance(domain=FIRST, software='piefed'), Instance(domain=ONION, software='piefed')
                session.add_all([first, hidden])
                session.flush()
                session.add_all([SiteDomain(domain=FIRST, scheme='https', is_primary=True, instance_id=first.id),
                                 SiteDomain(domain=ONION, scheme='http', federates=False, instance_id=hidden.id,
                                            private_key='a key', public_key='a key')])
                session.flush()
                onion_id = session.execute(text('SELECT id FROM site_domain WHERE domain = :d'),
                                           {'d': ONION}).scalar()
                bob = User(user_name='bob', email='bob@example.com', instance_id=hidden.id, site_domain_id=onion_id)
                reader = User(user_name='reader', email='reader@example.com', instance_id=first.id)
                session.add_all([bob, reader])
                session.flush()
                about_bob = Notification(user_id=reader.id, title='t', url=None, author_id=bob.id, notif_type=4)
                clean = Notification(user_id=reader.id, title='t', url='/admin/reports', notif_type=4)
                session.add_all([about_bob, clean])
                session.flush()
                assert [row.local_only for row in (about_bob, clean)] == [True, False]
                session.expire_all()
                assert session.execute(text('SELECT local_only FROM notification ORDER BY id')).scalars().all() \
                    == [True, False]
            session.close()
        finally:
            transaction.rollback()


def shapes(world, with_onion, with_first, onion_reply, first_reply):
    """Every kind of link, targets and author a notification is written with, and every link `notification_href`
    follows, about the onion's rows and the primary domain's, and the odd spellings.
    """
    post, first_post, in_first = world.post.id, world.first_post.id, world.in_first.id
    bob, first_bob = world.onion_bob.id, world.first_bob.id
    art, first_art = world.onion_art.id, world.first_art.id
    links = [None, '', '/', '/admin/reports', '/notifications', '/user/follow_requests', '/admin/reports?x=1#y',
             f'/post/{post}', f'/post/{first_post}', f'/post/{in_first}', '/post/2147483647', '/post/9999999999999',
             f'/post/{first_post}/comment/{onion_reply}#comment_{onion_reply}',
             f'/post/{first_post}/comment/{first_reply}#comment_{first_reply}',
             f'/post/{post}/comment/{first_reply}', f'/comment/{onion_reply}', f'/comment/{first_reply}#comment_1',
             f'https://{FIRST}/post/{post}', f'https://{FIRST}/post/{first_post}',
             f'https://{FIRST}/comment/{onion_reply}',
             f'https://{FIRST}:443/post/{first_post}', f'HTTPS://{FIRST.upper()}/post/{first_post}',
             f'https://{FIRST}/comment/{first_reply}', f'/chat/{with_onion}#message_5', f'/chat/{with_first}#message_5',
             f'/chat/ban_from_mod/{bob}/{first_art}', f'/chat/ban_from_mod/{first_bob}/{art}',
             f'/chat/ban_from_mod/{first_bob}/{first_art}', f'/chat/unban_from_mod/{first_bob}/{first_art}',
             f'/user/{bob}', f'/user/{first_bob}', f'/community/{art}', f'/community/{first_art}',
             f'/c/{ONION_ART}', '/c/art', f'/u/{ONION_BOB}', '/u/bob', '/u/quietotter', '/c/art/p/12/a-slug',
             '/admin/approve_registrations?user=3', f'/admin/community/{first_art}/move/{art}',
             f'http://{ONION}/post/in-first', f'http://{ONION.upper()}/u/bob', f'http://{ONION}/post/{first_post}',
             f'http://{ONION}/admin/reports', f'https://elsewhere.example/post/{post}',
             f'//{ONION}/post/1', f'/post/{first_post}\n', f'/post/{post}\n', f'/post/{first_post}/', '/post/0012']
    rows = [SimpleNamespace(url=link, targets={}, author_id=None) for link in links]
    targets = [{key: value} for key in ('post_id', 'suspect_post_id') for value in (post, first_post, in_first)]
    targets += [{key: value} for key in ('comment_id', 'suspect_comment_id') for value in (onion_reply, first_reply)]
    targets += [{key: value} for key in ('author_id', 'suspect_user_id') for value in (bob, first_bob)]
    targets += [{'community_id': art}, {'community_id': first_art}, {'post_id': str(post)}, {'post_id': True},
                {'post_id': float(post)}, {'post_id': [post]}, {'post': {'post_id': post}}, {'author_id': -1}]
    rows += [SimpleNamespace(url=f'/post/{first_post}', targets=json.loads(json.dumps(value)), author_id=None)
             for value in targets]
    rows += [SimpleNamespace(url=None, targets=None, author_id=author) for author in (bob, first_bob, 999999)]
    rows += [SimpleNamespace(url=f'/post/{first_post}', targets=[post], author_id=None)]
    return rows


def test_the_python_stamp_covers_every_notification_the_migrations_backfill_stamps(app, onion_hidden_on_clearnet_alpha):
    """The hook's rule (Python) and the backfill's frozen copy (SQL) must agree, or rows written before the
    migration and after it are stamped by different rules. Stamping more than the backfill is safe; stamping less
    is a leak: a notification that names an onion row but is unstamped is counted, and listed, on the clearnet."""
    onion_hidden_on_clearnet_alpha.onion_bob.alt_user_name = 'quietotter'
    for table, start in (('conversation', 5000), ('post_reply', 7000)):   # ids no row of another kind has
        db.session.execute(text(f"SELECT setval('{table}_id_seq', {start})"))
    with_onion, with_first = Conversation(user_id=onion_hidden_on_clearnet_alpha.first_bob.id), Conversation(user_id=onion_hidden_on_clearnet_alpha.first_bob.id)
    # In the session before they gain members: make_post_reply's commit would otherwise meet them through
    # User.conversations while they were not (SAWarning, and the members not saved by that flush)
    db.session.add_all([with_onion, with_first])
    with_onion.members.extend([onion_hidden_on_clearnet_alpha.first_bob, onion_hidden_on_clearnet_alpha.onion_bob])
    with_first.members.extend([onion_hidden_on_clearnet_alpha.first_bob, onion_hidden_on_clearnet_alpha.admin])
    first_reply = make_post_reply(onion_hidden_on_clearnet_alpha.first_post, onion_hidden_on_clearnet_alpha.first_bob, 'FIRSTREPLY')
    db.session.commit()
    rows = shapes(onion_hidden_on_clearnet_alpha, with_onion.id, with_first.id, onion_hidden_on_clearnet_alpha.reply.id, first_reply.id)
    # a feed's notification names it by `feed_id`, which the backfill predates: the hook stamps the onion's feed and a
    # first-filed one an onion account owns, and not the primary domain's own
    first, onion_domain = (domain_for_host(host) for host in (FIRST, ONION))
    feeds = [make_local_feed('onionfeed', True, onion_domain, onion_hidden_on_clearnet_alpha.onion_bob),
             make_local_feed('legacyfeed', True, first, onion_hidden_on_clearnet_alpha.onion_bob),
             make_local_feed('firstfeed', True, first, onion_hidden_on_clearnet_alpha.first_bob)]
    feed_rows = [SimpleNamespace(url=f'/post/{onion_hidden_on_clearnet_alpha.first_post.id}', targets={'feed_id': feed.id}, author_id=None)
                 for feed in feeds]
    assert local_only.notification_stamps(feed_rows, db.session) == [True, True, False]
    rows += feed_rows
    python = local_only.notification_stamps(rows, db.session)
    connection = db.session.connection()
    connection.exec_driver_sql(MIGRATION.HELPERS)
    try:
        frozen = [connection.execute(text(
            'SELECT notification_names_local_only(:url, CAST(:targets AS json), :author_id, :host)'),
            {'url': row.url, 'targets': json.dumps(row.targets), 'author_id': row.author_id, 'host': FIRST}).scalar()
            for row in rows]
    finally:
        connection.exec_driver_sql(MIGRATION.DROP_HELPERS)
    leaks = [(row.url, row.targets, row.author_id) for row, by_python, by_sql in zip(rows, python, frozen)
             if by_sql and not by_python]
    assert leaks == []
    clean = [(row.url, row.targets, row.author_id) for row, by_python in zip(rows, python) if not by_python]
    assert len(clean) > 20 and frozen.count(True) > 30, (clean, frozen)   # the shapes judge both ways
    db.session.rollback()


@pytest.mark.parametrize('unread_only', [True, False])
def test_the_count_reads_the_partial_index_of_the_stamped_notifications(app, onion_hidden_on_clearnet_alpha, unread_only):
    """The counts' predicate must be the index's own, `WHERE local_only`, or the planner cannot use the partial index
    and reads every notification of the account from the heap. The suite never ANALYZEs, so the sequential scan is
    turned off: what is left to choose is which index.
    """
    query = hidden_routes._stamped_notifications(onion_hidden_on_clearnet_alpha.first_bob.id, unread_only)
    sql = str(query.compile(dialect=postgresql.dialect(), compile_kwargs={'literal_binds': True}))
    db.session.execute(text('SET LOCAL enable_seqscan = off'))
    plan = '\n'.join(db.session.execute(text(f'EXPLAIN {sql}')).scalars())
    db.session.rollback()
    assert 'ix_notification_user_local_only' in plan, plan


def test_the_backfill_stamps_in_id_batches_and_leaves_no_helper(app, onion_hidden_on_clearnet_alpha):
    """Each batch is its own short UPDATE over an id range, so no statement holds the table for the whole scan; the
    stamps are the hook's, and the frozen rule is dropped once it is done.
    """
    rows = [stamped_notice(onion_hidden_on_clearnet_alpha.first_bob, url) for url in
            (f'/post/{onion_hidden_on_clearnet_alpha.first_post.id}', f'/post/{onion_hidden_on_clearnet_alpha.post.id}', f'/u/{ONION_BOB}', '/admin/reports', None)]
    stamps = [row.local_only for row in rows]
    db.session.execute(text('UPDATE notification SET local_only = false'))
    low, high = db.session.execute(text('SELECT min(id), max(id) FROM notification')).one()
    statements = queries_in(lambda: MIGRATION.backfill(db.session.connection(), FIRST, batch=2))
    db.session.commit()
    db.session.expire_all()
    assert [db.session.get(Notification, row.id).local_only for row in rows] == stamps == [False, True, True, False,
                                                                                           False]
    updates = [statement for statement in statements if statement.startswith('UPDATE notification')]
    assert len(updates) == len(range(low, high + 1, 2)) > 1, statements
    assert all('id >= %(start)s AND id < %(stop)s' in statement for statement in updates), statements
    assert db.session.execute(text('SELECT proname FROM pg_proc WHERE proname = ANY(:names)'),
                              {'names': list(HELPERS)}).scalars().all() == []


def test_the_backfill_reads_nothing_where_every_domain_federates(app):
    statements = queries_in(lambda: MIGRATION.backfill(db.session.connection(), FIRST, batch=2))
    db.session.rollback()
    assert [statement for statement in statements if statement.startswith(('UPDATE', 'SELECT min'))] == [], statements


class Operations:
    """Stands in for alembic's `op`, and records in order what the upgrade asks of it."""
    def __init__(self):
        self.calls = []

    def execute(self, sql):
        self.calls.append(' '.join(sql.split()))

    def get_bind(self):
        return 'the connection'

    def get_context(self):
        return self

    @contextmanager
    def autocommit_block(self):
        self.calls.append('autocommit')
        yield
        self.calls.append('end of autocommit')


def test_the_upgrade_commits_the_column_before_the_backfill(app, monkeypatch):
    """ADD COLUMN takes an ACCESS EXCLUSIVE lock until its transaction ends, so it is committed before the backfill
    starts, and the batches and the index (built CONCURRENTLY) run outside any long transaction.
    """
    operations = Operations()
    monkeypatch.setattr(MIGRATION, 'op', operations)
    monkeypatch.setattr(MIGRATION, 'backfill', lambda bind, host: operations.calls.append(('backfill', bind, host)))
    MIGRATION.upgrade()
    assert operations.calls == [
        'ALTER TABLE notification ADD COLUMN IF NOT EXISTS local_only boolean NOT NULL DEFAULT false',
        'autocommit',
        ('backfill', 'the connection', FIRST),
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_notification_user_local_only ON notification (user_id) '
        'WHERE local_only',
        'end of autocommit']


def corrupted(alpha):
    """Three notifications whose stamps are all wrong, as code without the hook leaves them (the first stamped though
    it names only the primary domain's post, the others unstamped though they name the onion's)."""
    rows = [stamped_notice(alpha.first_bob, url) for url in
            (f'/post/{alpha.first_post.id}', f'/post/{alpha.post.id}', f'/u/{ONION_BOB}')]
    db.session.execute(text('UPDATE notification SET local_only = (id = :id)'), {'id': rows[0].id})
    db.session.commit()
    return [row.id for row in rows]


@pytest.fixture
def commands(app):
    """A CLI runner with the app's commands."""
    cli.register(app)   # pyfedi.py registers the commands; the test app has none
    return app.test_cli_runner()


def stamps_of(ids):
    """The stored stamp of each notification, in the order of `ids`."""
    db.session.expire_all()
    return [db.session.get(Notification, id_).local_only for id_ in ids]


def test_restamp_notifications_since_an_id_stamps_those_and_is_idempotent(commands, onion_hidden_on_clearnet_alpha):
    """Run once after a deploy, it stamps what code without the hook wrote meanwhile."""
    ids = corrupted(onion_hidden_on_clearnet_alpha)
    first = commands.invoke(args=['restamp-notifications', '--since-id', str(ids[1])])
    again = commands.invoke(args=['restamp-notifications', '--since-id', str(ids[1])])
    assert (first.exit_code, first.output, again.exit_code, again.output) == \
        (0, 'notifications restamped: 2\n', 0, 'notifications restamped: 0\n')
    assert stamps_of(ids) == [True, True, True]   # the one before the id is left as it was


def test_restamp_notifications_since_a_time_or_all_of_them(commands, onion_hidden_on_clearnet_alpha):
    ids = corrupted(onion_hidden_on_clearnet_alpha)
    db.session.execute(text("UPDATE notification SET created_at = '2026-01-01' WHERE id = :id"), {'id': ids[1]})
    db.session.commit()
    since = commands.invoke(args=['restamp-notifications', '--since', '2026-06-01'])
    assert (since.exit_code, since.output, stamps_of(ids)) == (0, 'notifications restamped: 1\n', [True, False, True])
    everything = commands.invoke(args=['restamp-notifications', '--all'])
    assert (everything.exit_code, everything.output, stamps_of(ids)) == \
        (0, 'notifications restamped: 1\n', [True, True, True])


def test_restamping_never_clears_a_stamp(commands, onion_hidden_on_clearnet_alpha):
    """Over-including is the safe side, so a stamp the rule no longer gives (a stale domain list, a mistake in the rule)
    stays.
    """
    ids = corrupted(onion_hidden_on_clearnet_alpha)
    result = commands.invoke(args=['restamp-notifications', '--all'])
    assert (result.exit_code, stamps_of(ids)[0]) == (0, True)   # the first names only the primary domain's post


def test_restamping_goes_a_batch_at_a_time(app, onion_hidden_on_clearnet_alpha):
    ids = corrupted(onion_hidden_on_clearnet_alpha)
    statements = queries_in(lambda: local_only.restamp_notifications(batch=2))
    assert stamps_of(ids) == [True, True, True]
    assert len([statement for statement in statements if statement.startswith('SELECT notification.id')]) == 3


@pytest.mark.parametrize('arguments', [[], ['--all', '--since-id', '1'], ['--since', '2026-01-01', '--all']])
def test_restamp_notifications_wants_exactly_one_range(commands, arguments):
    result = commands.invoke(args=['restamp-notifications', *arguments])
    assert result.exit_code == 2 and 'exactly one of --since-id, --since and --all' in result.output
