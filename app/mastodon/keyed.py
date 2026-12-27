"""Pages ordered by when a thing was kept, newest first: a person's bookmarks, favourites, blocks, domain blocks and
scheduled statuses, and who favourited or boosted a status. Mastodon pages these by the marker, not by what it marks,
and names the next page in a Link header.

A cursor is digits, as a Mastodon id is: when the marker was made (microseconds since 2000), its table (0, or 1 for a
comment's) and its row id in ten digits, so cursors sort as the markers do. A malformed cursor bounds nothing. Each
source is cut at the bounds and the page is the top of the sources merged, as in app.mastodon.paging.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, asc, desc, func, or_

from app.mastodon.paging import DEFAULT_LIMIT, MAX_LIMIT, links

EPOCH = datetime(2000, 1, 1)
_ID_DIGITS = 10
_MAX_MICROS_DIGITS = 17
_BOUNDS = ('max_id', 'since_id', 'min_id')


@dataclass(frozen=True)
class Kept:
    """A query of (row shown, marker's created_at, marker's id), already filtered to the person's own markers; the
    marker's columns; and its table's place among the sources (`kind`)."""
    query: object
    created: object
    marker_id: object
    kind: int = 0


def cursor(when: datetime | None, kind: int, marker_id: int) -> str:
    """The cursor of a marker. One made before 2000, or at no known time, counts as made at EPOCH."""
    micros = max((when or EPOCH) - EPOCH, timedelta(0)) // timedelta(microseconds=1)
    return f'{micros}{kind}{marker_id:0{_ID_DIGITS}d}'


def parse(raw: str) -> tuple | None:
    """(moment, kind, marker id) of a cursor, or None for a value that is none."""
    if not raw or not raw.isdigit() or not _ID_DIGITS + 2 <= len(raw) <= _MAX_MICROS_DIGITS + _ID_DIGITS + 1:
        return None
    kind = int(raw[-_ID_DIGITS - 1])
    if kind > 1:
        return None
    return EPOCH + timedelta(microseconds=int(raw[:-_ID_DIGITS - 1])), kind, int(raw[-_ID_DIGITS:])


def limit_of(args, default: int = DEFAULT_LIMIT, most: int = MAX_LIMIT) -> int:
    """The page size asked for, held to 1 to `most`; `default` for none."""
    value = args.get('limit', '')
    return min(max(int(value), 1), most) if value.isdigit() else default


def _when(source: Kept):
    """The marker's time as the pages order it: EPOCH for a row that has none."""
    return func.coalesce(source.created, EPOCH)


def _before(source: Kept, at: tuple):
    """The clause for the markers older than `at`, a parsed cursor, in the merged order (time, kind, id)."""
    when, kind, marker_id = at
    column = _when(source)
    if source.kind < kind:
        return column <= when
    if source.kind > kind:
        return column < when
    return or_(column < when, and_(column == when, source.marker_id < marker_id))


def _after(source: Kept, at: tuple):
    """The clause for the markers newer than `at`, as _before."""
    when, kind, marker_id = at
    column = _when(source)
    if source.kind > kind:
        return column >= when
    if source.kind < kind:
        return column > when
    return or_(column > when, and_(column == when, source.marker_id > marker_id))


def page(sources: list[Kept], args, default: int = DEFAULT_LIMIT, most: int = MAX_LIMIT) -> tuple[list, str | None]:
    """The rows shown on the page `args` asks for, newest marker first, and the Link naming its neighbours (None for
    an empty page). Every row read counts for the Link, so a caller may drop some it will not show."""
    limit = limit_of(args, default, most)
    max_id, since_id, min_id = (parse(args.get(name, '')) for name in _BOUNDS)
    ascending = min_id is not None
    found = []
    for source in sources:
        query = source.query
        if max_id is not None:
            query = query.filter(_before(source, max_id))
        if since_id is not None:
            query = query.filter(_after(source, since_id))
        if min_id is not None:
            query = query.filter(_after(source, min_id))
        order = asc if ascending else desc
        rows = query.order_by(None).order_by(order(_when(source)), order(source.marker_id)).limit(limit).all()
        found += [(row, created or EPOCH, source.kind, marker_id) for row, created, marker_id in rows]
    found.sort(key=lambda entry: entry[1:], reverse=not ascending)
    found = found[:limit]
    if ascending:
        found.reverse()
    if not found:
        return [], None
    return [entry[0] for entry in found], links(cursor(*found[0][1:]), cursor(*found[-1][1:]))
