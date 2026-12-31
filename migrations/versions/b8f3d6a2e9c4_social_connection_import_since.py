"""When a Bluesky connection was last told to bring its member's own posts in, and which posts Bluesky has given

When an existing import was switched on is not known, so it counts from this upgrade: a catch-up must not publish what
a member wrote before asking for it. The keys of earlier posts are not needed for the same reason: those are older.
Those of posts and replies taken from other accounts are copied from atproto_record.

Revision ID: b8f3d6a2e9c4
Revises: e3a9c5d1f7b2
Create Date: 2026-12-31 15:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'b8f3d6a2e9c4'
down_revision = 'e3a9c5d1f7b2'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('social_connection', sa.Column('import_since', sa.DateTime()))
    op.execute("UPDATE social_connection SET import_since = now() AT TIME ZONE 'UTC' WHERE import_own")
    op.create_table('atproto_own_post',
                    sa.Column('connection_id', sa.Integer(),
                              sa.ForeignKey('social_connection.id', ondelete='CASCADE'), primary_key=True),
                    sa.Column('rkey', sa.String(length=64), primary_key=True))
    op.create_table('atproto_actor_post',
                    sa.Column('user_id', sa.Integer(), sa.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True),
                    sa.Column('rkey', sa.String(length=64), primary_key=True))
    op.execute("INSERT INTO atproto_actor_post (user_id, rkey) SELECT DISTINCT coalesce(c.user_id, p.user_id), "
               "r.rkey FROM atproto_record r JOIN post p ON p.id = r.post_id "
               "LEFT JOIN post_reply c ON c.id = r.post_reply_id WHERE r.direction = 'in' AND r.collection = 'app.bsky.feed.post'")


def downgrade():
    op.drop_table('atproto_actor_post')
    op.drop_table('atproto_own_post')
    op.drop_column('social_connection', 'import_since')
