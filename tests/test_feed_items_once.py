"""A feed lists a community once (feed_item's unique constraint) and its num_communities is the number it lists, however
the community got there; and migration b5d1f7a3c9e2, which cleans up what older versions stored."""
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from app import db
from app.activitypub.routes import process_add
from app.models import ActivityPubLog, Feed, FeedItem
from app.utils import get_task_session
from tests.factories import make_community, make_feed, make_feed_item, make_instance, make_user

MIGRATION = Path(__file__).resolve().parent.parent / 'migrations' / 'versions' / \
    'b5d1f7a3c9e2_filter_anywhere_and_unique_feed_items.py'


@pytest.fixture
def listed(app, db_session):
    """(feed, community): a remote feed that lists no community yet."""
    make_instance('test.piefed.local', software='piefed')
    instance = make_instance('peer.example', software='piefed')
    make_user(None, 'admin', local=True)
    feed = make_feed(instance)
    community = make_community('listed')
    db.session.commit()
    return feed, community


def stored(feed):
    """(rows, count) as the database has them."""
    db.session.expire_all()
    return FeedItem.query.filter_by(feed_id=feed.id).count(), db.session.get(Feed, feed.id).num_communities


def test_listing_a_community_twice_lists_and_counts_it_once(listed):
    feed, community = listed
    assert feed.list_community(community.id) is True
    assert feed.list_community(community.id) is False
    db.session.commit()
    assert stored(feed) == (1, 1)


def test_the_database_refuses_a_second_row(listed):
    feed, community = listed
    make_feed_item(feed, community)
    db.session.commit()
    with pytest.raises(IntegrityError):
        make_feed_item(feed, community)
        db.session.commit()
    db.session.rollback()


def test_a_repeated_add_from_a_feed_changes_nothing(app, listed, monkeypatch):
    """A peer may send one Add again under a new id."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    feed, community = listed
    activity = {'id': 'https://peer.example/add/1', 'type': 'Add', 'object': {'id': community.public_url()}}
    session = get_task_session()
    try:
        with patch('app.activitypub.routes.find_actor_or_create_cached',
                   side_effect=lambda *a, **k: session.merge(community)):
            for number in (1, 2):
                process_add(activity, MagicMock(), None, session.get(Feed, feed.id), False,
                            f'https://peer.example/add/{number}', activity, session)
    finally:
        session.close()
    assert stored(feed) == (1, 1)
    assert [log.result for log in ActivityPubLog.query.order_by(ActivityPubLog.id)] == ['success', 'ignored']


def test_a_deleted_community_leaves_the_count_of_the_feeds_that_listed_it(listed):
    feed, community = listed
    feed.list_community(community.id)
    feed.list_community(make_community('staying').id)
    db.session.commit()
    community.delete_dependencies()
    assert stored(feed) == (1, 1)


def test_the_migration_keeps_the_oldest_row_and_counts_afresh(listed):
    feed, community = listed
    ids = (feed.id, community.id)
    db.session.close()
    spec = importlib.util.spec_from_file_location('feed_item_migration', MIGRATION)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == 'e7b3c9a1d5f2'
    with db.engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text("SET LOCAL lock_timeout = '5s'"))
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
                assert 'anywhere_keywords' not in {c['name'] for c in inspect(connection).get_columns('filter')}
                made = [connection.execute(text('INSERT INTO feed_item (feed_id, community_id) VALUES (:f, :c) '
                                                'RETURNING id'), {'f': ids[0], 'c': ids[1]}).scalar() for _ in range(3)]
                connection.execute(text('UPDATE feed SET num_communities = 7 WHERE id = :f'), {'f': ids[0]})
                migration.upgrade()
            assert connection.execute(text('SELECT id FROM feed_item')).scalars().all() == made[:1]
            assert connection.execute(text('SELECT num_communities FROM feed WHERE id = :f'),
                                      {'f': ids[0]}).scalar() == 1
            assert 'uq_feed_item_feed_community' in {
                found['name'] for found in inspect(connection).get_unique_constraints('feed_item')}
        finally:
            transaction.rollback()
