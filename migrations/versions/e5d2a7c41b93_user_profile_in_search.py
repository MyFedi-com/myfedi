"""user_profile_in_search: a member lets search engines crawl their profile page (app/profile_search.py)

Revision ID: e5d2a7c41b93
Revises: 51a3708a9c99
Create Date: 2026-12-14 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'e5d2a7c41b93'
down_revision = '51a3708a9c99'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('profile_in_search', sa.Boolean(), nullable=False, server_default='false'))


def downgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('profile_in_search')
