"""Migration 9e99070afe06, which fills `post.reply_count_cross_posted` where it is NULL and gives it a server default.
The column was added nullable with no default, and the model's `default=0` applies only to rows the ORM inserts. The
decrements in app/shared/reply.py skip a NULL, but its increments (restoring a reply) would still raise on one.
"""
import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from app import db
from app.constants import SRC_API
from app.models import PostReply
from app.shared.reply import mod_remove_reply
from tests.factories import (bearer, make_community, make_community_member,
                             make_instance, make_post, make_post_reply,
                             make_user)


def upgrade():
    """Run the migration's own `upgrade` on the test's session, so that the SQL under test is the file's."""
    path = next(Path(__file__).parent.parent.glob('migrations/versions/9e99070afe06_*.py'))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with Operations.context(MigrationContext.configure(db.session.connection())):
        migration.upgrade()


def _seed_removable_reply():
    """A moderator, a post and a reply on it that the moderator may remove. The instance and the first user must take id
    1 before make_community, which hardcodes both. That user also keeps the moderator off id 1, who is always an admin.
    """
    instance = make_instance('remote.example')
    burn = make_user(instance, 'burn-the-id-1-seat', local=True)
    assert burn.id == 1, 'the id-1 admin trap moved; re-derive before trusting this'

    moderator = make_user(instance, 'mod', local=True)
    author = make_user(instance, 'author', local=True)
    community = make_community('microblogs')
    make_community_member(moderator, community, is_moderator=True)
    post = make_post(community, author, 'https://test.piefed.local/post/1')
    reply = make_post_reply(post, author, 'a reply')
    db.session.commit()
    return moderator, post, reply


def test_a_null_cross_posted_count_no_longer_makes_mod_remove_reply_raise(app, db_session):
    """The server default only covers an INSERT, so a row can still be set to NULL. The removal must succeed on one."""
    moderator, post, reply = _seed_removable_reply()
    db.session.execute(text('UPDATE post SET reply_count_cross_posted = NULL '
                            'WHERE id = :id'), {'id': post.id})
    db.session.commit()
    db.session.expire_all()

    mod_remove_reply(reply.id, 'spam', SRC_API, bearer(moderator))

    db.session.expire_all()
    assert db.session.get(PostReply, reply.id).deleted is True


def test_the_backfill_sql_repairs_a_null_row_to_reply_count(app, db_session):
    """Not to 0: for a post with no cross-posts the column is defined as its own reply_count. That is set to 7 here so
    that no other value can match by chance.
    """
    moderator, post, reply = _seed_removable_reply()
    db.session.execute(text('UPDATE post SET reply_count = 7, '
                            'reply_count_cross_posted = NULL WHERE id = :id'),
                       {'id': post.id})
    db.session.commit()

    upgrade()
    db.session.commit()
    db.session.expire_all()

    repaired = db.session.execute(
        text('SELECT reply_count_cross_posted FROM post WHERE id = :id'),
        {'id': post.id}).scalar()
    assert repaired == 7

    mod_remove_reply(reply.id, 'spam', SRC_API, bearer(moderator))
    db.session.expire_all()
    after = db.session.execute(
        text('SELECT reply_count_cross_posted FROM post WHERE id = :id'),
        {'id': post.id}).scalar()
    assert after == 6


def test_the_backfill_leaves_a_non_null_row_alone(app, db_session):
    """Without its WHERE clause the update would overwrite every sum over a cross-post set with the post's own count.
    The two counts differ here, so that would show.
    """
    moderator, post, reply = _seed_removable_reply()
    db.session.execute(text('UPDATE post SET reply_count = 7, '
                            'reply_count_cross_posted = 99 WHERE id = :id'),
                       {'id': post.id})
    db.session.commit()

    upgrade()
    db.session.commit()

    untouched = db.session.execute(
        text('SELECT reply_count_cross_posted FROM post WHERE id = :id'),
        {'id': post.id}).scalar()
    assert untouched == 99


def test_the_column_has_a_server_default_of_zero(app, db_session):
    """Raw SQL on purpose: the ORM supplies `default=0` itself, so an ORM insert would pass without the migration."""
    instance = make_instance('remote.example')
    author = make_user(instance, 'author', local=True)
    community = make_community('microblogs')
    db.session.commit()

    db.session.execute(text(
        'INSERT INTO post (user_id, community_id, title, type, posted_at, '
        'last_active, ap_id) VALUES (:u, :c, :t, 0, now(), now(), :ap)'),
        {'u': author.id, 'c': community.id, 't': 'a post',
         'ap': 'https://test.piefed.local/post/default-probe'})
    db.session.commit()

    value = db.session.execute(text(
        "SELECT reply_count_cross_posted FROM post WHERE ap_id = :ap"),
        {'ap': 'https://test.piefed.local/post/default-probe'}).scalar()
    assert value == 0
