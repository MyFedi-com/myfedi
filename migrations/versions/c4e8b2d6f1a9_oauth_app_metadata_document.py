"""oauth_app: a client named by a Client ID Metadata Document (spec 2026-12-18-c2s-api-design.md §8): client_id
widened to hold its https URL, and metadata_until, when its document is fetched again

Revision ID: c4e8b2d6f1a9
Revises: e4c8a1f7b3d2
Create Date: 2026-12-18 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'c4e8b2d6f1a9'
down_revision = 'e4c8a1f7b3d2'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('oauth_app', schema=None) as batch_op:
        batch_op.alter_column('client_id', existing_type=sa.String(length=64), type_=sa.String(length=2000),
                              existing_nullable=False)
        batch_op.add_column(sa.Column('metadata_until', sa.DateTime(), nullable=True))


def downgrade():
    op.execute("DELETE FROM oauth_app WHERE client_id LIKE 'https://%'")   # their codes and tokens go with them
    with op.batch_alter_table('oauth_app', schema=None) as batch_op:
        batch_op.drop_column('metadata_until')
        batch_op.alter_column('client_id', existing_type=sa.String(length=2000), type_=sa.String(length=64),
                              existing_nullable=False)
