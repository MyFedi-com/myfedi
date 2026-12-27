"""`parse_ban_expiry` (app/activitypub/util.py), the parser of the ban expiry a peer sends in a Block. The unit is pure:
no app context, database or fixtures.

Input it cannot read gives None, meaning a permanent ban, and never raises: an error would roll the whole ban back, so
a peer could drop any ban of its users by sending a malformed date.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.activitypub.util import parse_ban_expiry


def _future_iso(**delta):
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


def test_no_expiry_field_at_all_is_none():
    assert parse_ban_expiry({'type': 'Block'}) is None


def test_expires_with_a_trailing_z_is_parsed_as_utc():
    """Lemmy sends 'Z'-suffixed timestamps."""
    assert parse_ban_expiry({'expires': '2099-03-04T05:06:07Z'}) == \
        datetime(2099, 3, 4, 5, 6, 7, tzinfo=timezone.utc)


def test_a_naive_timestamp_is_assumed_to_be_utc():
    assert parse_ban_expiry({'expires': '2099-03-04T05:06:07'}) == \
        datetime(2099, 3, 4, 5, 6, 7, tzinfo=timezone.utc)


def test_a_non_utc_offset_is_preserved_as_the_same_instant():
    assert parse_ban_expiry({'expires': '2099-03-04T05:06:07+02:00'}) == \
        datetime(2099, 3, 4, 3, 6, 7, tzinfo=timezone.utc)


def test_end_time_is_used_when_expires_is_absent():
    assert parse_ban_expiry({'endTime': '2088-11-12T13:14:15Z'}) == \
        datetime(2088, 11, 12, 13, 14, 15, tzinfo=timezone.utc)


def test_expires_wins_when_both_keys_are_present():
    assert parse_ban_expiry({'expires': '2099-03-04T05:06:07Z',
                             'endTime': '2088-11-12T13:14:15Z'}) == \
        datetime(2099, 3, 4, 5, 6, 7, tzinfo=timezone.utc)


def test_an_empty_expires_falls_through_to_end_time():
    """An empty `expires` counts as absent, not as a date that cannot be read."""
    assert parse_ban_expiry({'expires': '', 'endTime': '2088-11-12T13:14:15Z'}) == \
        datetime(2088, 11, 12, 13, 14, 15, tzinfo=timezone.utc)


def test_the_pendulum_fallback_is_reachable_and_not_dead_code():
    """`'2099-001'` is an ISO ordinal date, which `datetime.fromisoformat` rejects and `pendulum.parse` reads. It is the
    only value here that tells the fallback from the primary parser."""
    assert parse_ban_expiry({'expires': '2099-001'}) == \
        datetime(2099, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize('raw', [
    '2020-01-01T00:00:00Z',
    '1999-12-31T23:59:59+00:00',
])
def test_an_already_expired_ban_is_permanent(raw):
    """A ban whose expiry has already passed cannot be a temporary one."""
    assert parse_ban_expiry({'expires': raw}) is None


def test_a_moment_in_the_past_is_rejected_but_the_near_future_is_kept():
    """Pins the boundary as 'now'. A pair, so neither half can pass by the comparison being ignored."""
    assert parse_ban_expiry({'expires': _future_iso(seconds=-5)}) is None
    assert parse_ban_expiry({'expires': _future_iso(hours=1)}) is not None


@pytest.mark.parametrize('raw', [
    'not-a-real-date',
    'yesterday',
    '2099-13-45T99:99:99Z',   # ISO-shaped but impossible
    '{}',
])
def test_unparseable_input_is_treated_as_no_expiry(raw):
    assert parse_ban_expiry({'expires': raw}) is None


@pytest.mark.parametrize('raw', [0, 12345, [], {}, True])
def test_non_string_values_are_treated_as_no_expiry(raw):
    """Peer JSON is untrusted, so `expires` need not be a string at all."""
    assert parse_ban_expiry({'expires': raw}) is None


@pytest.mark.parametrize('raw', ['P1D', '2999-01-01/2999-02-01'])
def test_a_duration_or_an_interval_is_treated_as_no_expiry(raw):
    """pendulum.parse reads these as a Duration and an Interval, which have no tzinfo. Only a moment in time is an
    expiry."""
    assert parse_ban_expiry({'expires': raw}) is None
