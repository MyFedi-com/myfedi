"""Unused time on a lower tier taken off a higher one's first payment

Revision ID: e3a9c5d1f7b2
Revises: d7b1f4a9c2e6
Create Date: 2026-12-30 21:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'e3a9c5d1f7b2'
down_revision = 'd7b1f4a9c2e6'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('tier_credit',
                    sa.Column('id', sa.Integer(), primary_key=True),
                    sa.Column('user_id', sa.Integer(), sa.ForeignKey('user.id', ondelete='CASCADE'), nullable=False),
                    sa.Column('offer_id', sa.Integer(), sa.ForeignKey('offer.id', ondelete='CASCADE'), nullable=False),
                    sa.Column('amount_minor', sa.BigInteger(), nullable=False),
                    sa.Column('expected_minor', sa.BigInteger(), nullable=False),
                    sa.Column('created_at', sa.DateTime(), nullable=False),
                    sa.Column('promo_code_use_id', sa.Integer(), sa.ForeignKey('promo_code_use.id', ondelete='SET NULL')),
                    sa.Column('payment_id', sa.Integer(), sa.ForeignKey('payment.id', ondelete='CASCADE')),
                    sa.Column('subscription_id', sa.Integer(),
                              sa.ForeignKey('member_subscription.id', ondelete='CASCADE')),
                    sa.Column('sources', sa.JSON()))
    op.create_index('ix_tier_credit_user_id', 'tier_credit', ['user_id'])
    op.create_index('ix_tier_credit_payment_id', 'tier_credit', ['payment_id'])


def downgrade():
    op.drop_table('tier_credit')
