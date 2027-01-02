"""When a member first showed that the domain name they brought is theirs

A member who runs one already keeps it.

Revision ID: c4e8a1d7b3f6
Revises: f2b7d9c4a1e8
Create Date: 2027-01-01 21:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'c4e8a1d7b3f6'
down_revision = 'f2b7d9c4a1e8'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('domain_check', sa.Column('proved_at', sa.DateTime()))
    op.execute("UPDATE domain_check SET proved_at = now() AT TIME ZONE 'utc' WHERE code IS NOT NULL")


def downgrade():
    op.drop_column('domain_check', 'proved_at')
