"""Which later subscription took over the time a replaced one still had

Revision ID: b7e1c4f9a2d6
Revises: e3a9c5d1f7b2
Create Date: 2026-12-31 20:30:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'b7e1c4f9a2d6'
down_revision = 'e3a9c5d1f7b2'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('member_subscription', sa.Column('replaced_by_id', sa.Integer()))
    op.create_foreign_key('member_subscription_replaced_by_id_fkey', 'member_subscription', 'member_subscription',
                          ['replaced_by_id'], ['id'], ondelete='SET NULL')
    op.create_index('ix_member_subscription_replaced_by_id', 'member_subscription', ['replaced_by_id'])


def downgrade():
    op.drop_index('ix_member_subscription_replaced_by_id', 'member_subscription')
    op.drop_constraint('member_subscription_replaced_by_id_fkey', 'member_subscription', type_='foreignkey')
    op.drop_column('member_subscription', 'replaced_by_id')
