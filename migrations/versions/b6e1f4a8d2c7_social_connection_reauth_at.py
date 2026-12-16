"""social_connection.reauth_at: since when a connected account needs reconnecting, so that one whose service limits how
long its data is kept after access ends (YouTube) is deleted in time (spec 2026-11-13-connected-accounts-design.md §20)

Revision ID: b6e1f4a8d2c7
Revises: e5d2a7c41b93
Create Date: 2026-12-15 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'b6e1f4a8d2c7'
down_revision = 'e5d2a7c41b93'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('social_connection', schema=None) as batch_op:
        batch_op.add_column(sa.Column('reauth_at', sa.DateTime(), nullable=True))
    op.execute("UPDATE social_connection SET reauth_at = (now() AT TIME ZONE 'utc') WHERE state = 'reauth'")


def downgrade():
    with op.batch_alter_table('social_connection', schema=None) as batch_op:
        batch_op.drop_column('reauth_at')
