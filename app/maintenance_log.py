"""How often the reverse proxy served its maintenance page in the last 24 hours, for the admin home's usage counts.

The proxy serves that page when the app cannot answer (502, 504: down or restarting) or is down for planned
maintenance (503), so the app never sees those requests and cannot count them itself. Instead the proxy writes one
JSON line per maintenance page it served to a file the app can read, `MAINTENANCE_LOG`, with at least `ts` (Unix
seconds) and `status`, and no client data. Caddy's access log does this with a `log` that skips every request but its
`handle_errors` page, its format filter deleting `request` and `resp_headers`. The files Caddy rolls the log into sit
beside it as `<stem>-<time><suffix>` and are read too.

Only MAINTENANCE_STATUSES count. The log can hold other lines: Caddy answers a plain HTTP request with its automatic
redirect to HTTPS (308) before any of the site's directives run, so nothing there can keep it out of the site's log.

Read when the admin home renders: the proxy keeps the files small (it rolls them by size and age), and anything
older than the window is skipped. Unset, nothing is shown; a log directory that cannot be read shows as unavailable.
"""
import json
import time
from collections import Counter
from pathlib import Path
from typing import NamedTuple

from flask import current_app

WINDOW_SECONDS = 24 * 60 * 60
MAINTENANCE_STATUSES = (502, 503, 504)   # what the proxy serves the page with


class MaintenanceUsage(NamedTuple):
    total: int
    by_status: list[tuple[int, int]]   # (HTTP status, pages), by status


def log_files(path: Path) -> list[Path]:
    """The log and the files the proxy rolled it into, those that exist."""
    rolled = sorted(path.parent.glob(f'{path.stem}-*{path.suffix}'))
    return [file for file in [*rolled, path] if file.is_file()]


def maintenance_page_24h(now: float | None = None) -> MaintenanceUsage | None:
    """The maintenance pages served in the 24 hours before `now` (Unix seconds; now when None), by status. None when
    no log is configured, or its directory cannot be read."""
    configured = current_app.config.get('MAINTENANCE_LOG') or ''
    if not configured:
        return None
    path = Path(configured)
    if not path.parent.is_dir():
        current_app.logger.warning(f'usage stats: the maintenance log directory {path.parent} cannot be read')
        return None
    since = (time.time() if now is None else now) - WINDOW_SECONDS
    counts: Counter[int] = Counter()
    for file in log_files(path):
        try:
            with file.open(encoding='utf-8', errors='replace') as lines:
                for line in lines:
                    status = _counted_status(line, since)
                    if status is not None:
                        counts[status] += 1
        except OSError as e:
            current_app.logger.warning(f'usage stats: could not read the maintenance log {file}: {e}')
            return None
    return MaintenanceUsage(sum(counts.values()), sorted(counts.items()))


def _counted_status(line: str, since: float) -> int | None:
    """The status of one maintenance page logged since `since`, else None: a line that does not parse, lacks either
    field or is older is skipped, as a line cut off by a roll would be, and so is any other status."""
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if not isinstance(entry, dict):
        return None
    stamp, status = entry.get('ts'), entry.get('status')
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or stamp < since:
        return None
    if isinstance(status, bool) or not isinstance(status, int) or status not in MAINTENANCE_STATUSES:
        return None
    return status
