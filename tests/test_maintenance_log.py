"""app/maintenance_log.py: the maintenance pages the reverse proxy served in the last 24 hours, read from the JSON
lines it writes (one per page, `ts` and `status`), the files it rolled the log into included."""
import json

import pytest

from app.maintenance_log import MaintenanceUsage, WINDOW_SECONDS, log_files, maintenance_page_24h

NOW = 1_800_000_000.0


def write(path, *entries):
    with path.open('a') as out:
        for entry in entries:
            out.write((entry if isinstance(entry, str) else json.dumps(entry)) + '\n')


@pytest.fixture
def log(app, tmp_path, monkeypatch):
    path = tmp_path / 'maintenance.log'
    monkeypatch.setitem(app.config, 'MAINTENANCE_LOG', str(path))
    return path


def test_nothing_is_counted_without_a_log_configured(app, monkeypatch):
    monkeypatch.setitem(app.config, 'MAINTENANCE_LOG', '')
    with app.app_context():
        assert maintenance_page_24h(NOW) is None


def test_pages_are_counted_by_status(app, log):
    write(log, {'ts': NOW - 10, 'status': 502}, {'ts': NOW - 20, 'status': 503}, {'ts': NOW - 30, 'status': 502},
          {'ts': NOW - 40, 'status': 504, 'size': 19, 'duration': 0.01})
    with app.app_context():
        assert maintenance_page_24h(NOW) == MaintenanceUsage(4, [(502, 2), (503, 1), (504, 1)])


def test_only_the_statuses_the_page_is_served_with_count(app, log):
    """Caddy logs its automatic redirect to HTTPS (308) beside the pages; it is no maintenance page."""
    write(log, {'ts': NOW - 1, 'status': 308, 'size': 0}, {'ts': NOW - 2, 'status': 502}, {'ts': NOW - 3, 'status': 200},
          {'ts': NOW - 4, 'status': 500})
    with app.app_context():
        assert maintenance_page_24h(NOW) == MaintenanceUsage(1, [(502, 1)])


def test_only_the_last_24_hours_count(app, log):
    write(log, {'ts': NOW - WINDOW_SECONDS - 1, 'status': 502}, {'ts': NOW - WINDOW_SECONDS, 'status': 503},
          {'ts': int(NOW) - 5, 'status': 504})
    with app.app_context():
        assert maintenance_page_24h(NOW) == MaintenanceUsage(2, [(503, 1), (504, 1)])


def test_now_defaults_to_the_clock(app, log, monkeypatch):
    monkeypatch.setattr('app.maintenance_log.time.time', lambda: NOW)
    write(log, {'ts': NOW - 1, 'status': 502}, {'ts': NOW - WINDOW_SECONDS - 1, 'status': 502})
    with app.app_context():
        assert maintenance_page_24h() == MaintenanceUsage(1, [(502, 1)])


def test_a_log_not_written_yet_is_no_pages(app, log):
    """Caddy creates the file on the first page it logs: until then, none were served."""
    with app.app_context():
        assert maintenance_page_24h(NOW) == MaintenanceUsage(0, [])


def test_a_log_directory_that_cannot_be_read_is_unavailable(app, tmp_path, caplog, monkeypatch):
    monkeypatch.setitem(app.config, 'MAINTENANCE_LOG', str(tmp_path / 'missing' / 'maintenance.log'))
    with app.app_context():
        assert maintenance_page_24h(NOW) is None
    assert 'cannot be read' in caplog.text


def test_a_log_file_that_cannot_be_read_is_unavailable(app, log, caplog, monkeypatch):
    write(log, {'ts': NOW - 1, 'status': 502})

    def refuse(self, *args, **kwargs):
        raise PermissionError(13, 'Permission denied')

    monkeypatch.setattr('app.maintenance_log.Path.open', refuse)
    with app.app_context():
        assert maintenance_page_24h(NOW) is None
    assert 'could not read the maintenance log' in caplog.text


@pytest.mark.parametrize('line', [
    'not json',
    '{"ts": 1799999999',                          # cut off by a roll
    '[1, 2]',
    '{"status": 502}',
    '{"ts": 1799999999}',
    '{"ts": "1799999999", "status": 502}',
    '{"ts": true, "status": 502}',
    '{"ts": 1799999999, "status": "502"}',
    '{"ts": 1799999999, "status": true}',
    '{"ts": 1799999999, "status": 502.0}',
])
def test_a_line_that_is_not_a_page_is_skipped(app, log, line):
    write(log, line, {'ts': NOW - 1, 'status': 503})
    with app.app_context():
        assert maintenance_page_24h(NOW) == MaintenanceUsage(1, [(503, 1)])


def test_the_files_the_log_was_rolled_into_are_read_too(app, log):
    rolled = log.parent / 'maintenance-2026-12-19T10-00-00.000.log'
    write(rolled, {'ts': NOW - 3600, 'status': 502})
    write(log, {'ts': NOW - 1, 'status': 502})
    write(log.parent / 'other.log', {'ts': NOW - 1, 'status': 504})   # not the log's
    (log.parent / 'maintenance-dir.log').mkdir()                        # not a file
    with app.app_context():
        assert log_files(log) == [rolled, log]
        assert maintenance_page_24h(NOW) == MaintenanceUsage(2, [(502, 2)])


def test_pages_are_counted_by_method_and_kind_most_first(app, log):
    """The proxy names each page's method and kind of request (2026-12-22): a federation delivery the sender retries
    is told apart from a person who saw the page."""
    write(log, {'ts': NOW - 1, 'status': 502, 'method': 'POST', 'kind': 'inbox'},
          {'ts': NOW - 2, 'status': 502, 'method': 'GET', 'kind': 'page'},
          {'ts': NOW - 3, 'status': 503, 'method': 'POST', 'kind': 'inbox'},
          {'ts': NOW - 4, 'status': 502, 'method': 'GET', 'kind': 'activitypub'})
    with app.app_context():
        assert maintenance_page_24h(NOW) == MaintenanceUsage(
            4, [(502, 3), (503, 1)], [('POST', 'inbox', 2), ('GET', 'activitypub', 1), ('GET', 'page', 1)])


@pytest.mark.parametrize('extra', [
    {},                                          # logged before the proxy recorded them
    {'method': 'GET'}, {'kind': 'page'},         # only one of the two
    {'method': 'get', 'kind': 'page'},           # not a method
    {'method': 'GET', 'kind': 'Page'}, {'method': 'GET', 'kind': 'x' * 33},
    {'method': 'GET', 'kind': '<script>'}, {'method': 'GET', 'kind': 7}, {'method': ['GET'], 'kind': 'page'},
])
def test_a_page_without_a_plausible_method_and_kind_counts_only_by_status(app, log, extra):
    write(log, {'ts': NOW - 1, 'status': 502, **extra}, {'ts': NOW - 2, 'status': 502, 'method': 'GET', 'kind': 'page'})
    with app.app_context():
        assert maintenance_page_24h(NOW) == MaintenanceUsage(2, [(502, 2)], [('GET', 'page', 1)])


def test_an_old_or_other_status_line_counts_by_request_neither(app, log):
    write(log, {'ts': NOW - WINDOW_SECONDS - 1, 'status': 502, 'method': 'POST', 'kind': 'inbox'},
          {'ts': NOW - 1, 'status': 308, 'method': 'GET', 'kind': 'page'})
    with app.app_context():
        assert maintenance_page_24h(NOW) == MaintenanceUsage(0, [], [])
