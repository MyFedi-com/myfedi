"""What freezing a member site needs: its last day, what its owner was told, and who ended a subscription

Revision ID: d7b1f4a9c2e6
Revises: c3f8a5d1e7b4
Create Date: 2026-12-30 04:00:00.000000

A subscription cancelled before this has the end its member's cancelling set, and no other record of it. One that the
organizer reward stopped has an end too, and `reward_stopped_at` beside it.
"""
from alembic import op
import sqlalchemy as sa

revision = 'd7b1f4a9c2e6'
down_revision = 'c3f8a5d1e7b4'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('member_site', sa.Column('last_day', sa.Date()))
    op.add_column('member_site', sa.Column('told', sa.String(10)))
    op.add_column('member_subscription', sa.Column('cancelled_at', sa.DateTime()))
    op.execute("UPDATE member_subscription SET cancelled_at = timezone('utc', now()) "
               'WHERE ends_at IS NOT NULL AND reward_stopped_at IS NULL')


def downgrade():
    op.drop_column('member_subscription', 'cancelled_at')
    op.drop_column('member_site', 'told')
    op.drop_column('member_site', 'last_day')
