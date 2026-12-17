"""calm reading: user.home_seen_at (the Community home's "You're caught up"), user.reading_style ('standard' or
'calm') and community_member.feed_level (0 front page, 1 quiet, 2 saved) (spec 2026-12-17-calm-reading-design.md)

Revision ID: c8e4a2f6d1b9
Revises: f2b7d9a4c6e8
Create Date: 2026-12-17 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'c8e4a2f6d1b9'
down_revision = 'f2b7d9a4c6e8'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('home_seen_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('reading_style', sa.String(length=10), nullable=False, server_default='standard'))
    with op.batch_alter_table('community_member', schema=None) as batch_op:
        batch_op.add_column(sa.Column('feed_level', sa.SmallInteger(), nullable=False, server_default='0'))


def downgrade():
    with op.batch_alter_table('community_member', schema=None) as batch_op:
        batch_op.drop_column('feed_level')
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('reading_style')
        batch_op.drop_column('home_seen_at')
