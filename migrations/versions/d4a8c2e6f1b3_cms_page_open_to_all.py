"""A CMS page may be open to every visitor, with no bot check

Revision ID: d4a8c2e6f1b3
Revises: b8f3d6a2e9c4
Create Date: 2027-01-01 12:00:00.000000

Every page that is already there stays behind the bot check: the column defaults to false.
"""
from alembic import op
import sqlalchemy as sa

revision = 'd4a8c2e6f1b3'
down_revision = 'b8f3d6a2e9c4'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('cms_page', schema=None) as batch_op:
        batch_op.add_column(sa.Column('open_to_all', sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade():
    with op.batch_alter_table('cms_page', schema=None) as batch_op:
        batch_op.drop_column('open_to_all')
