"""Filtering Mastodon's /api/v1/directory into a list of handles to follow, for the admin federation page. Mastodon has
no communities to import, so its opt-in profile directory is read instead. Also the paging of that directory, and
reading a server's software from its nodeinfo.
"""

import unittest

from app.admin.util import directory_candidates


def account(acct='someone', statuses=100, followers=50, bot=False):
    """One entry as Mastodon's /api/v1/directory returns it. `acct` is a bare username for an account local to the
    queried server.
    """
    return {
        'acct': acct,
        'statuses_count': statuses,
        'followers_count': followers,
        'bot': bot,
    }


class TestDirectoryCandidates(unittest.TestCase):
    """directory_candidates: which entries become handles, and the counts of what was left out."""

    def test_bare_acct_gains_the_queried_domain(self):
        handles, _ = directory_candidates([account(acct='wakko')], 'mastodon.example',
                                          minimum_statuses=1, minimum_followers=1,
                                          exclude_bots=True, limit=10)
        self.assertEqual(handles, ['wakko@mastodon.example'])

    def test_already_qualified_acct_is_left_alone(self):
        handles, _ = directory_candidates([account(acct='wakko@elsewhere.example')],
                                          'mastodon.example', minimum_statuses=1,
                                          minimum_followers=1, exclude_bots=True, limit=10)
        self.assertEqual(handles, ['wakko@elsewhere.example'])

    def test_below_minimum_statuses_excluded(self):
        handles, stats = directory_candidates([account(statuses=5)], 'mastodon.example',
                                              minimum_statuses=50, minimum_followers=1,
                                              exclude_bots=True, limit=10)
        self.assertEqual(handles, [])
        self.assertEqual(stats['below_minimum_statuses'], 1)

    def test_below_minimum_followers_excluded(self):
        handles, stats = directory_candidates([account(followers=2)], 'mastodon.example',
                                              minimum_statuses=1, minimum_followers=10,
                                              exclude_bots=True, limit=10)
        self.assertEqual(handles, [])
        self.assertEqual(stats['below_minimum_followers'], 1)

    def test_bots_excluded_when_flag_set(self):
        handles, stats = directory_candidates([account(bot=True)], 'mastodon.example',
                                              minimum_statuses=1, minimum_followers=1,
                                              exclude_bots=True, limit=10)
        self.assertEqual(handles, [])
        self.assertEqual(stats['bots'], 1)

    def test_bots_included_when_flag_clear(self):
        handles, _ = directory_candidates([account(acct='botty', bot=True)], 'mastodon.example',
                                          minimum_statuses=1, minimum_followers=1,
                                          exclude_bots=False, limit=10)
        self.assertEqual(handles, ['botty@mastodon.example'])

    def test_limit_caps_the_result(self):
        accounts = [account(acct=f'user{i}') for i in range(10)]
        handles, stats = directory_candidates(accounts, 'mastodon.example',
                                              minimum_statuses=1, minimum_followers=1,
                                              exclude_bots=True, limit=3)
        self.assertEqual(len(handles), 3)
        self.assertEqual(stats['candidates'], 10, 'stats report everything that passed the filters')

    def test_missing_counts_are_treated_as_zero(self):
        handles, _ = directory_candidates([{'acct': 'sparse'}], 'mastodon.example',
                                          minimum_statuses=1, minimum_followers=1,
                                          exclude_bots=True, limit=10)
        self.assertEqual(handles, [])

    def test_entry_without_acct_is_skipped(self):
        handles, _ = directory_candidates([{'statuses_count': 100, 'followers_count': 100}],
                                          'mastodon.example', minimum_statuses=1,
                                          minimum_followers=1, exclude_bots=True, limit=10)
        self.assertEqual(handles, [])

    def test_stats_total_counts_everything_seen(self):
        accounts = [account(statuses=5), account(followers=1), account(bot=True), account()]
        _, stats = directory_candidates(accounts, 'mastodon.example', minimum_statuses=50,
                                        minimum_followers=10, exclude_bots=True, limit=10)
        self.assertEqual(stats['seen'], 4)
        self.assertEqual(stats['candidates'], 1)


class TestFetchDirectory(unittest.TestCase):
    """Paging /api/v1/directory over a stubbed network. It must stop, even against a large or hostile host that never
    runs out of pages.
    """

    def _stub(self, pages):
        """A fake get_request that serves each page in turn, and the list of params it was called with."""
        calls = []

        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

            def close(self):
                pass

        def fake_get(url, params=None, **kwargs):
            calls.append(params or {})
            index = len(calls) - 1
            return FakeResponse(pages[index] if index < len(pages) else [])

        return fake_get, calls

    def test_stops_on_a_short_page(self):
        from app.admin import util as admin_util
        fake_get, calls = self._stub([[account(acct=f'u{i}') for i in range(80)], [account()]])
        original = admin_util.get_request
        admin_util.get_request = fake_get
        try:
            accounts = admin_util.fetch_mastodon_directory('https://mastodon.example', max_pages=10)
        finally:
            admin_util.get_request = original

        self.assertEqual(len(accounts), 81)
        self.assertEqual(len(calls), 2, 'a short page ends the paging')

    def test_max_pages_caps_a_host_that_never_returns_a_short_page(self):
        from app.admin import util as admin_util
        full_page = [account(acct=f'u{i}') for i in range(80)]
        fake_get, calls = self._stub([full_page] * 50)
        original = admin_util.get_request
        admin_util.get_request = fake_get
        try:
            accounts = admin_util.fetch_mastodon_directory('https://mastodon.example', max_pages=3)
        finally:
            admin_util.get_request = original

        self.assertEqual(len(calls), 3, 'paging must stop at max_pages')
        self.assertEqual(len(accounts), 240)

    def test_offset_advances_between_pages(self):
        from app.admin import util as admin_util
        full_page = [account(acct=f'u{i}') for i in range(80)]
        fake_get, calls = self._stub([full_page, full_page, []])
        original = admin_util.get_request
        admin_util.get_request = fake_get
        try:
            admin_util.fetch_mastodon_directory('https://mastodon.example', max_pages=5)
        finally:
            admin_util.get_request = original

        offsets = [int(c.get('offset', 0)) for c in calls]
        self.assertEqual(offsets[:3], [0, 80, 160])


class TestRemoteInstanceSoftware(unittest.TestCase):
    """Reading software.name out of a server's nodeinfo. A document of an unexpected shape must give a clear message,
    not a KeyError.
    """

    def _stub(self, payloads):
        """A fake get_request that serves each payload in turn, and the list of URLs asked for."""
        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload
                self.text = ''

            def json(self):
                return self._payload

            def close(self):
                pass

        calls = []

        def fake_get(url, params=None, **kwargs):
            calls.append(url)
            return FakeResponse(payloads[len(calls) - 1])

        return fake_get, calls

    def _run(self, payloads):
        """The software name found and the URLs asked for, given what the server answers."""
        import app.utils as app_utils   # where remote_instance_software lives
        from app.admin import util as admin_util
        fake_get, calls = self._stub(payloads)
        original = app_utils.get_request
        app_utils.get_request = fake_get
        try:
            return admin_util.remote_instance_software('https://mastodon.example'), calls
        finally:
            app_utils.get_request = original

    def test_reads_software_name_from_schema_2_0(self):
        nodeinfo = {'links': [{'rel': 'http://nodeinfo.diaspora.software/ns/schema/2.0',
                               'href': 'https://mastodon.example/nodeinfo/2.0'}]}
        software, calls = self._run([nodeinfo, {'software': {'name': 'mastodon'}}])
        self.assertEqual(software, 'mastodon')
        self.assertEqual(calls[0], 'https://mastodon.example/.well-known/nodeinfo')

    def test_reads_software_name_from_schema_2_1(self):
        nodeinfo = {'links': [{'rel': 'http://nodeinfo.diaspora.software/ns/schema/2.1',
                               'href': 'https://mastodon.example/nodeinfo/2.1'}]}
        software, _ = self._run([nodeinfo, {'software': {'name': 'mastodon'}}])
        self.assertEqual(software, 'mastodon')

    def test_name_is_lowercased(self):
        """Callers compare the name with a lower-case literal."""
        nodeinfo = {'links': [{'rel': 'http://nodeinfo.diaspora.software/ns/schema/2.0',
                               'href': 'https://mastodon.example/nodeinfo/2.0'}]}
        software, _ = self._run([nodeinfo, {'software': {'name': 'Mastodon'}}])
        self.assertEqual(software, 'mastodon')

    def test_no_recognised_schema_link_and_no_nodeinfo2_raises(self):
        nodeinfo = {'links': [{'rel': 'http://example.com/other', 'href': 'https://x/y'}]}
        with self.assertRaisesRegex(Exception, 'no NodeInfo2 software'):
            self._run([nodeinfo, {}])

    def test_missing_links_raises_rather_than_keyerror_escaping(self):
        with self.assertRaisesRegex(Exception, 'no NodeInfo2 software'):
            self._run([{'nope': True}, ''])

    def test_no_nodeinfo_2_falls_back_to_nodeinfo2(self):
        """Castopod answers /.well-known/nodeinfo with a 404 and `""`, and serves only NodeInfo2."""
        nodeinfo2 = {'version': '1.0', 'server': {'name': 'Castopod', 'software': 'Castopod', 'version': '1.13.5'}}
        software, calls = self._run(['', nodeinfo2])
        self.assertEqual(software, 'castopod')
        self.assertEqual(calls[1], 'https://mastodon.example/.well-known/x-nodeinfo2')
