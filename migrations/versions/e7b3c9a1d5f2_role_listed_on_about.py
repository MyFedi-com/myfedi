"""A role says whether its holders are named as the site's moderators

Revision ID: e7b3c9a1d5f2
Revises: c4e8b2d6f1a9
Create Date: 2026-12-19 12:00:00.000000

role.listed_on_about: its holders are named on /about ("It is moderated by") and beside the admins in the API's site
document. `listed_publicly` did both and also put the role's name on profiles, so a badge role that a subscription tier
carries named every subscriber as a moderator. The new setting starts on for each role listed publicly that no tier
carries (the seeded Staff role among them), which keeps today's list minus the tier roles' holders.
"""
from alembic import op
import sqlalchemy as sa

revision = 'e7b3c9a1d5f2'
down_revision = 'c4e8b2d6f1a9'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('role', sa.Column('listed_on_about', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.execute('UPDATE role SET listed_on_about = true WHERE listed_publicly AND NOT built_in '
               'AND id NOT IN (SELECT role_id FROM offer_role)')


def downgrade():
    op.drop_column('role', 'listed_on_about')
