"""tests/conftest.py pins usage_stats' module-level clock so that keep_window_warm counts as just run in every test.

Unpinned, it would fire on a worker's first recorded visit and again after every WARM_EVERY_SECONDS, and a test whose
Redis double has no `touch` would fail only then. tests/test_usage_stats.py exercises it on purpose.
"""
from app import usage_stats


def test_the_window_counts_as_just_warmed_in_every_test():
    assert usage_stats._last_warmed is not None
    assert usage_stats.time.monotonic() - usage_stats._last_warmed < usage_stats.WARM_EVERY_SECONDS


def test_so_a_request_never_warms_it_in_a_test_that_is_not_about_it(app, monkeypatch):
    touched = []

    class Redis:
        def touch(self, *keys):
            touched.append(keys)

        def pipeline(self, transaction=False):
            raise AssertionError('keep_window_warm ran')

    usage_stats.keep_window_warm(Redis(), usage_stats.utcnow())
    assert touched == []
