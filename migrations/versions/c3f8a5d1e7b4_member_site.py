"""Offers that include a site, and the hosted domains members run

Revision ID: c3f8a5d1e7b4
Revises: a6d2e8c4f1b9
Create Date: 2026-12-29 23:00:00.000000

No offer kept so far includes a site. The downgrade leaves each member site's role, which nothing gives any more, for an
admin to delete, and takes it from whoever held it.
"""
from alembic import op
import sqlalchemy as sa

revision = 'c3f8a5d1e7b4'
down_revision = 'a6d2e8c4f1b9'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('offer', sa.Column('includes_site', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        'member_site',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('owner_id', sa.Integer(),
                  sa.ForeignKey('user.id', name='fk_member_site_owner_id', ondelete='SET NULL')),
        sa.Column('site_domain_id', sa.Integer(),
                  sa.ForeignKey('site_domain.id', name='fk_member_site_site_domain_id', ondelete='CASCADE'),
                  nullable=False),
        sa.Column('role_id', sa.Integer(), sa.ForeignKey('role.id', name='fk_member_site_role_id'), nullable=False),
        sa.Column('state', sa.String(10), nullable=False, server_default='active'),
        sa.Column('ended_because', sa.String(10)),
        sa.Column('own_name', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('frozen_at', sa.DateTime()),
        sa.Column('kept_at', sa.DateTime()),
        sa.UniqueConstraint('owner_id'),
        sa.UniqueConstraint('site_domain_id'),
        sa.UniqueConstraint('role_id'))


def downgrade():
    op.execute('DELETE FROM role_grant WHERE role_id IN (SELECT role_id FROM member_site)')
    op.drop_table('member_site')
    op.drop_column('offer', 'includes_site')
