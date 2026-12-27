"""activitypub_visibility: the audience an object's `to` and `cc` declare."""
import unittest

from app.activitypub.addressing import activitypub_visibility

PUBLIC_SPELLINGS = [
    'https://www.w3.org/ns/activitystreams#Public',
    'as:Public',
    'Public',
]
FOLLOWERS = 'https://m.example/users/alice/followers'


class TestActivityPubVisibility(unittest.TestCase):

    """Public in `to` is public and in `cc` unlisted. A followers URL with no Public is followers-only, and anything
    else is direct.
    """
    def test_public_in_to_all_spellings(self):
        for spelling in PUBLIC_SPELLINGS:
            with self.subTest(spelling=spelling):
                self.assertEqual(
                    activitypub_visibility({'to': [spelling], 'cc': [FOLLOWERS]}), 'public')

    def test_unlisted_all_spellings(self):
        for spelling in PUBLIC_SPELLINGS:
            with self.subTest(spelling=spelling):
                self.assertEqual(
                    activitypub_visibility({'to': [FOLLOWERS], 'cc': [spelling]}), 'unlisted')

    def test_followers_only(self):
        self.assertEqual(activitypub_visibility({'to': [FOLLOWERS], 'cc': []}), 'followers')

    def test_followers_url_in_cc_only(self):
        self.assertEqual(activitypub_visibility({'to': [], 'cc': [FOLLOWERS]}), 'followers')

    def test_direct(self):
        self.assertEqual(
            activitypub_visibility({'to': ['https://m.example/users/bob'], 'cc': []}), 'direct')

    def test_to_as_bare_string(self):
        """JSON-LD allows a single value in place of a list."""
        self.assertEqual(
            activitypub_visibility({'to': 'https://www.w3.org/ns/activitystreams#Public'}), 'public')

    def test_cc_as_bare_string(self):
        self.assertEqual(
            activitypub_visibility({'to': FOLLOWERS, 'cc': 'as:Public'}), 'unlisted')

    def test_both_absent(self):
        """Taking it for public would show something its sender may have meant for few."""
        self.assertEqual(activitypub_visibility({'type': 'Note'}), 'direct')

    def test_non_dict(self):
        self.assertEqual(activitypub_visibility(None), 'direct')

    def test_non_string_entries_ignored(self):
        self.assertEqual(
            activitypub_visibility({'to': [None, 123, 'as:Public']}), 'public')

    def test_public_wins_over_followers_in_to(self):
        self.assertEqual(
            activitypub_visibility({'to': ['as:Public', FOLLOWERS]}), 'public')
