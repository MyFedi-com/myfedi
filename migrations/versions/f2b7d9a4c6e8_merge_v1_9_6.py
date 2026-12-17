"""merge the v1.9.6 migrations with this fork's

Revision ID: f2b7d9a4c6e8
Revises: b6e1f4a8d2c7, bd67763f355e
Create Date: 2026-12-16 12:00:00.000000

Merging v1.9.6 left two heads: this branch's at b6e1f4a8d2c7 and upstream's chain from d1dce63596e0 (a column for a
default compaction level, the modlog's remove_data, instance_ban's auto_ban) ending at bd67763f355e. They touch no
column in common.

From v1.9.6 the end of an instance_ban lifts the account's own ban only when the row is marked auto_ban. Until then the
end of any row did, and the ban a home instance gave its own account carried its expiry nowhere else: copied here onto
the account, such a ban still ends when it was to. An auto-ban made before the column existed is a banned remote
account's row from an instance other than its own (the inbox writes no other kind), so it is marked: its end and the
banning instance's Undo lift it as before. A database with none of those rows is left as it is.
"""
from alembic import op

revision = 'f2b7d9a4c6e8'
down_revision = ('b6e1f4a8d2c7', 'bd67763f355e')
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''
        UPDATE "user" SET banned_until = instance_ban.banned_until
        FROM instance_ban
        WHERE instance_ban.user_id = "user".id
          AND instance_ban.instance_id = "user".instance_id
          AND instance_ban.banned_until IS NOT NULL
          AND "user".ap_id IS NOT NULL
          AND "user".banned IS TRUE
          AND "user".banned_until IS NULL
    ''')
    op.execute('''
        UPDATE instance_ban SET auto_ban = TRUE
        FROM "user"
        WHERE instance_ban.user_id = "user".id
          AND instance_ban.instance_id <> "user".instance_id
          AND "user".ap_id IS NOT NULL
          AND "user".banned IS TRUE
    ''')


def downgrade():
    pass
