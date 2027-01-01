"""Whether each hosted domain works

A domain hosted already counts as working, so its certificate never waits for the first check.

Revision ID: f2b7d9c4a1e8
Revises: d4a8c2e6f1b3
Create Date: 2027-01-01 18:30:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'f2b7d9c4a1e8'
down_revision = 'd4a8c2e6f1b3'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('domain_check',
                    sa.Column('site_domain_id', sa.Integer(),
                              sa.ForeignKey('site_domain.id', name='fk_domain_check_site_domain_id', ondelete='CASCADE'),
                              primary_key=True, autoincrement=False),
                    sa.Column('checked_at', sa.DateTime()),
                    sa.Column('problem', sa.String(20)),
                    sa.Column('problem_name', sa.String(260)),
                    sa.Column('detail', sa.String(50)),
                    sa.Column('www', sa.Boolean()),
                    sa.Column('dns_right_at', sa.DateTime()),
                    sa.Column('worked_at', sa.DateTime()),
                    sa.Column('lost_since', sa.DateTime()),
                    sa.Column('code_missing_since', sa.DateTime()),
                    sa.Column('unknown_since', sa.DateTime()),
                    sa.Column('uncertified_at', sa.DateTime()),
                    sa.Column('code', sa.String(32)),
                    sa.Column('started_at', sa.DateTime()),
                    sa.Column('staff_told_at', sa.DateTime()))
    op.execute("INSERT INTO domain_check (site_domain_id, dns_right_at, worked_at) "
               "SELECT id, now() AT TIME ZONE 'utc', now() AT TIME ZONE 'utc' FROM site_domain")


def downgrade():
    op.drop_table('domain_check')
