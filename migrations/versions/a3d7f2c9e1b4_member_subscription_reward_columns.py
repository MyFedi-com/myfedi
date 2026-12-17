"""member_subscription.renewal_noticed_at and reward_stopped_at, for the organizer reward
(spec 2026-12-17-organizer-referral-reward-design.md D4, OR13): renewal_noticed_at, when the member was told the next
reward period will not follow, so they are told once; reward_stopped_at, when the reward stopped this subscription
renewing at its provider, so a renewal the member turns back on is stopped again while a reward period follows, and a
stop no reward followed is told and reminded of

Revision ID: a3d7f2c9e1b4
Revises: b6e1f4a8d2c7
Create Date: 2026-12-17 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'a3d7f2c9e1b4'
down_revision = 'b6e1f4a8d2c7'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('member_subscription', schema=None) as batch_op:
        batch_op.add_column(sa.Column('renewal_noticed_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('reward_stopped_at', sa.DateTime(), nullable=True))


def downgrade():
    with op.batch_alter_table('member_subscription', schema=None) as batch_op:
        batch_op.drop_column('reward_stopped_at')
        batch_op.drop_column('renewal_noticed_at')
