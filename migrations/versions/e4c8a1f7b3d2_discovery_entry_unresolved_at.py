"""discovery_entry.unresolved_at: when sync_discovery last found the entry's actor did not resolve to a community, so
it is not fetched again until UNRESOLVED_RETRY_DAYS (7) have passed, rather than twice every night

Revision ID: e4c8a1f7b3d2
Revises: a3d7f2c9e1b4
Create Date: 2026-12-18 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'e4c8a1f7b3d2'
down_revision = 'a3d7f2c9e1b4'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('discovery_entry', schema=None) as batch_op:
        batch_op.add_column(sa.Column('unresolved_at', sa.DateTime(), nullable=True))


def downgrade():
    with op.batch_alter_table('discovery_entry', schema=None) as batch_op:
        batch_op.drop_column('unresolved_at')
