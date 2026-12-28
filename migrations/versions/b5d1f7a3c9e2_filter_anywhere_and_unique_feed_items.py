"""Filter keywords that match inside words, and one feed_item per community of a feed

Revision ID: b5d1f7a3c9e2
Revises: e7b3c9a1d5f2
Create Date: 2026-12-28 12:00:00.000000

filter.anywhere_keywords names the keywords that match inside a longer word (Mastodon's whole_word false). It starts
empty: every keyword kept so far matches whole words.

feed_item could hold a community twice in one feed, which counted it twice and left it listed after a removal. The oldest
row of each pair is kept, a unique constraint stops new ones, and feed.num_communities becomes the number of rows, as
adding a community did not always count it. The removed rows are copies, so a downgrade does not put them back.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = 'b5d1f7a3c9e2'
down_revision = 'e7b3c9a1d5f2'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('filter', sa.Column('anywhere_keywords', postgresql.ARRAY(sa.String()), nullable=False,
                                      server_default='{}'))
    op.execute('LOCK TABLE feed_item IN SHARE ROW EXCLUSIVE MODE')
    op.execute('DELETE FROM feed_item later USING feed_item first WHERE later.feed_id = first.feed_id '
               'AND later.community_id = first.community_id AND later.id > first.id')
    op.create_unique_constraint('uq_feed_item_feed_community', 'feed_item', ['feed_id', 'community_id'])
    op.execute('UPDATE feed SET num_communities = held.communities FROM (SELECT feed.id, COUNT(feed_item.id) AS '
               'communities FROM feed LEFT JOIN feed_item ON feed_item.feed_id = feed.id GROUP BY feed.id) AS held '
               'WHERE feed.id = held.id AND feed.num_communities IS DISTINCT FROM held.communities')


def downgrade():
    op.drop_constraint('uq_feed_item_feed_community', 'feed_item', type_='unique')
    op.drop_column('filter', 'anywhere_keywords')
