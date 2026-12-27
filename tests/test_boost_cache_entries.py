"""`boost_cache_entries`: the JSON kept in a post's `post_boosts` column, made from rows of (user id, ap_id, display
name, boosted at).
"""
import unittest
from datetime import datetime

from app.utils import boost_cache_entries


class TestBoostCacheEntries(unittest.TestCase):
    """The rows are plain tuples, so no database is needed."""

    def test_single_remote_booster(self):
        """The timestamp becomes ISO text, since the cache is JSON."""
        rows = [(7, 'alice@m.example', 'alice', datetime(2026, 8, 23, 12, 30, 0))]
        self.assertEqual(boost_cache_entries(rows), [{
            'user_id': 7,
            'ap_id': 'alice@m.example',
            'display_name': 'alice',
            'created_at': '2026-08-23T12:30:00',
        }])

    def test_local_booster_has_no_ap_id(self):
        """A local user has no ap_id, and the cache holds an empty string for it."""
        rows = [(3, None, 'bob', datetime(2026, 8, 23, 9, 0, 0))]
        self.assertEqual(boost_cache_entries(rows)[0]['ap_id'], '')

    def test_missing_timestamp(self):
        rows = [(3, None, 'bob', None)]
        self.assertEqual(boost_cache_entries(rows)[0]['created_at'], '')

    def test_order_preserved(self):
        """The caller decides the order."""
        rows = [
            (1, None, 'first', datetime(2026, 8, 23, 10, 0, 0)),
            (2, None, 'second', datetime(2026, 8, 23, 11, 0, 0)),
        ]
        names = [entry['display_name'] for entry in boost_cache_entries(rows)]
        self.assertEqual(names, ['first', 'second'])

    def test_empty(self):
        self.assertEqual(boost_cache_entries([]), [])
