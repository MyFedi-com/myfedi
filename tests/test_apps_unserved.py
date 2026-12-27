"""interop/apps/unserved.py: the calls PieFed answered 404, 405 or 5xx in a harness run, folded and counted."""
import io

from interop.apps import unserved

LOG = '''\
10.90.0.5 - - [28/Nov/2026:08:00:00 +0000] "GET /api/v1/accounts/3/featured_tags HTTP/1.1" 404 52 "-" "Mastodon"
10.90.0.5 - - [28/Nov/2026:08:00:01 +0000] "GET /api/v1/accounts/5/featured_tags?limit=40 HTTP/1.1" 404 52 "-" "x"
10.90.0.5 - - [28/Nov/2026:08:00:02 +0000] "POST /api/v1/reports HTTP/1.1" 405 10 "-" "x"
10.90.0.5 - - [28/Nov/2026:08:00:03 +0000] "GET /api/v1/timelines/home HTTP/1.1" 200 900 "-" "x"
a line that is no request at all
'''


def test_unserved_folds_ids_and_queries_and_counts():
    assert unserved.unserved(LOG.splitlines()) == {
        '404 GET /api/v1/accounts/:id/featured_tags': 2, '405 POST /api/v1/reports': 1}


def test_main_prints_the_most_frequent_first(monkeypatch, capsys):
    monkeypatch.setattr('sys.stdin', io.StringIO(LOG))
    assert unserved.main() == 0
    assert capsys.readouterr().out.splitlines() == [
        '     2 404 GET /api/v1/accounts/:id/featured_tags', '     1 405 POST /api/v1/reports']


def test_a_server_error_is_unserved_too():
    log = '10.90.0.5 - - [28/Nov/2026:08:00:00 +0000] "GET /api/v1/users/me/subscriptions/exist?uris=a HTTP/1.1" ' \
          '500 30 "-" "x"\n10.90.0.5 - - [28/Nov/2026:08:00:01 +0000] "GET /api/v1/videos/7 HTTP/1.1" 502 0 "-" "x"\n'
    assert unserved.unserved(log.splitlines()) == {
        '500 GET /api/v1/users/me/subscriptions/exist': 1, '502 GET /api/v1/videos/:id': 1}
