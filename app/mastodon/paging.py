"""Mastodon's paging: `max_id`, `since_id` and `min_id` bound a page, `limit` sizes it (20, at most 40), and a `Link`
header names the next and previous pages, without which some apps show no second page.

A timeline may draw on posts and comments both. Each source is ordered by (posted_at, table, row id), which the
posted_at index serves, and is cut at the bounds; the page is the top of the sources merged. Ids follow that order to
the second (app.mastodon.ids)."""
from dataclasses import dataclass
from urllib.parse import urlencode

from flask import request
from sqlalchemy import and_, asc, desc, func, or_

from app.mastodon.ids import bound, kind_of, posted, status_id
from app.models import PostReply

DEFAULT_LIMIT = 20
MAX_LIMIT = 40
_BOUNDS = ('max_id', 'since_id', 'min_id')


@dataclass(frozen=True)
class Window:
    """The page a request asks for, made by `window`: each bound a (posted, table, row id) or None, and the size."""
    max_id: tuple | None
    since_id: tuple | None
    min_id: tuple | None
    limit: int


def window(args, may_read) -> Window:
    """The page asked for by `args`; a bound that is no status id is no bound, a limit that is no number the default.
    `may_read(row)` says whether the viewer may read a row a bound names (app.mastodon.ids.bound)."""
    try:
        limit = int(args.get('limit', DEFAULT_LIMIT))
    except ValueError:
        limit = DEFAULT_LIMIT
    return Window(*(bound(args.get(name, ''), may_read) for name in _BOUNDS), limit=min(max(limit, 1), MAX_LIMIT))


@dataclass(frozen=True)
class Source:
    """A query of posts or of comments, already filtered for the viewer, and its model."""
    query: object
    model: object


def _posted_column(model):
    """When a row was posted, in SQL, as app.mastodon.ids.posted. Only a comment can lack posted_at; it then has
    created_at."""
    return func.coalesce(model.posted_at, model.created_at) if model is PostReply else model.posted_at


def _kind(model) -> int:
    """app.mastodon.ids.kind_of for a model."""
    return 1 if model is PostReply else 0


def _before(model, at: tuple):
    """The clause for the rows older than `at`, a bound, in the merged order."""
    when, kind, row_id = at
    column = _posted_column(model)
    if _kind(model) < kind:
        return column <= when
    if _kind(model) > kind:
        return column < when
    return or_(column < when, and_(column == when, model.id < row_id))


def _after(model, at: tuple):
    """The clause for the rows newer than `at`, as _before."""
    when, kind, row_id = at
    column = _posted_column(model)
    if _kind(model) > kind:
        return column >= when
    if _kind(model) < kind:
        return column > when
    return or_(column > when, and_(column == when, model.id > row_id))


def _key(row) -> tuple:
    """The merged order's key of a row."""
    return posted(row), kind_of(row), row.id


def page(sources: list[Source], win: Window) -> list:
    """The rows of one page, newest first."""
    rows = []
    ascending = win.min_id is not None  # the page is the oldest rows newer than min_id, as Mastodon gives them
    for source in sources:
        query, model = source.query, source.model
        if win.max_id is not None:
            query = query.filter(_before(model, win.max_id))
        if win.since_id is not None:
            query = query.filter(_after(model, win.since_id))
        if win.min_id is not None:
            query = query.filter(_after(model, win.min_id))
        order = asc if ascending else desc
        rows += query.order_by(None).order_by(order(_posted_column(model)), order(model.id)).limit(win.limit).all()
    rows.sort(key=_key, reverse=not ascending)
    rows = rows[:win.limit]
    return rows if not ascending else rows[::-1]


def links(newest: str, oldest: str) -> str:
    """`Link` naming the next page (older than `oldest`) and the previous one (newer than `newest`), keeping the
    request's other arguments."""
    kept = [(name, value) for name, value in request.args.items(multi=True) if name not in _BOUNDS]
    base = request.base_url
    older = f'{base}?{urlencode(kept + [("max_id", oldest)])}'
    newer = f'{base}?{urlencode(kept + [("min_id", newest)])}'
    return f'<{older}>; rel="next", <{newer}>; rel="prev"'


def link_header(rows: list) -> str | None:
    """`links` for a page of statuses, None for an empty one."""
    return links(status_id(rows[0]), status_id(rows[-1])) if rows else None
