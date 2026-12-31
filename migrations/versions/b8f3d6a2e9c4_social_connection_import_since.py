"""When a Bluesky connection was last told to bring its member's own posts in

When an existing import was switched on is not known, so it counts from this upgrade: a catch-up must not publish what
a member wrote before asking for it.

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


def downgrade():
    op.drop_column('social_connection', 'import_since')
