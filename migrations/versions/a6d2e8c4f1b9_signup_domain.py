"""The domain that accounts made by choosing an offer belong to

Revision ID: a6d2e8c4f1b9
Revises: b5d1f7a3c9e2
Create Date: 2026-12-28 23:30:00.000000

offer.signup_domain_id is NULL on every offer kept so far: an account belongs to the domain it is made on.
"""
from alembic import op
import sqlalchemy as sa

revision = 'a6d2e8c4f1b9'
down_revision = 'b5d1f7a3c9e2'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('offer', sa.Column('signup_domain_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_offer_signup_domain', 'offer', 'site_domain', ['signup_domain_id'], ['id'],
                          ondelete='SET NULL')


def downgrade():
    op.drop_constraint('fk_offer_signup_domain', 'offer', type_='foreignkey')
    op.drop_column('offer', 'signup_domain_id')
