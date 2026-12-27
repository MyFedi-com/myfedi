"""app.rfc3339.utc_z: a time as RFC 3339 in UTC ending in Z. isoformat() + 'Z' written by hand, which a test here
forbids in app/, makes the invalid '...+00:00Z' of any aware time that reaches it.
"""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.rfc3339 import utc_z

NAIVE = datetime(2026, 1, 2, 3, 4, 5, 123456)


@pytest.mark.parametrize('moment', [NAIVE, NAIVE.replace(tzinfo=timezone.utc),
                                    datetime(2026, 1, 2, 8, 34, 5, 123456, tzinfo=timezone(timedelta(hours=5, minutes=30))),
                                    datetime(2026, 1, 1, 22, 4, 5, 123456, tzinfo=timezone(timedelta(hours=-5)))],
                         ids=['naive', 'utc', 'east', 'west-across-midnight'])
def test_any_time_is_that_moment_in_utc_with_a_z(moment):
    assert utc_z(moment, 'microseconds') == '2026-01-02T03:04:05.123456Z'
    assert utc_z(moment) == '2026-01-02T03:04:05.123456Z'
    assert utc_z(moment, 'milliseconds') == '2026-01-02T03:04:05.123Z'


def test_auto_leaves_out_fractions_of_zero_and_microseconds_keeps_them():
    whole = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert utc_z(whole) == '2026-01-02T03:04:05Z'
    assert utc_z(whole, 'microseconds') == '2026-01-02T03:04:05.000000Z'


def test_no_time_is_made_rfc_3339_by_hand():
    """Every such time goes through utc_z, so none of them can become '+00:00Z'."""
    hand_built = re.compile(r'''isoformat\([^)]*\)\s*\+\s*['"]Z['"]''')
    found = [f'{path}:{number}' for path in sorted(Path('app').rglob('*.py')) if path != Path('app/rfc3339.py')
             for number, line in enumerate(path.read_text().splitlines(), 1) if hand_built.search(line)]
    assert found == []
