"""Lemmy 1.0's cursor paging over PieFed's numbered pages. A request sends `page_cursor` and `limit`; an answer is
PagedResponse, `{items, next_page?, prev_page?}`. A cursor is a page number in decimal: the first page has none, and
anything that is not a positive number is refused as Lemmy refuses a cursor it cannot read. A list merged from several
tables uses a keyset cursor instead (keyset_cursor, keyset)."""
from datetime import datetime, timedelta

from flask import request

MAX_LIMIT = 50  # Lemmy's own
EPOCH = datetime(1970, 1, 1)  # naive, as the stored times are, in UTC


def page() -> int:
    """The page `page_cursor` names, 1 when none is given."""
    cursor = request.args.get('page_cursor') or ''
    if not cursor:
        return 1
    if not cursor.isdigit() or int(cursor) < 1:
        raise Exception('couldnt_parse_pagination_token')
    return int(cursor)


def limit(default: int | None = None) -> int | None:
    """`limit` as given (1 to 50, `invalid_fetch_limit` outside), or `default` when none is."""
    given = request.args.get('limit') or ''
    if not given:
        return default
    if not given.isdigit() or not 1 <= int(given) <= MAX_LIMIT:
        raise Exception('invalid_fetch_limit')
    return int(given)


def arguments(default_limit: int | None = None) -> dict:
    """The page and limit as alpha's handlers take them: `page`, and `limit` when one applies."""
    chosen = limit(default_limit)
    return {'page': page(), **({'limit': chosen} if chosen is not None else {})}


def paged(items: list, has_next: bool) -> dict:
    """PagedResponse: `items`, a cursor to the next page when there is one, and to the previous past the first."""
    current = page()
    answer = {'items': items}
    if has_next:
        answer['next_page'] = str(current + 1)
    if current > 1:
        answer['prev_page'] = str(current - 1)
    return answer



def keyset_cursor(time: datetime, *keys: int) -> str:
    """A keyset cursor: the position of the last entry a page answered, `<microseconds>_<key>...`. It names a position,
    not a row, so following it looks nothing up. For a list merged from several tables, which page numbers cannot page
    cheaply."""
    return '_'.join([str((time - EPOCH) // timedelta(microseconds=1)), *(str(key) for key in keys)])


def keyset(parts: int = 2) -> tuple | None:
    """The position the query's `page_cursor` names, as (time, key...); None for none. Anything not of the shape a
    keyset_cursor writes is refused, whatever it is, with the one answer."""
    given = request.args.get('page_cursor') or ''
    if not given:
        return None
    pieces = given.split('_')
    if len(pieces) != parts or not all(piece.isdigit() for piece in pieces):
        raise Exception('couldnt_parse_pagination_token')
    micros, *keys = (int(piece) for piece in pieces)
    try:
        return (EPOCH + timedelta(microseconds=micros), *keys)
    except OverflowError:
        raise Exception('couldnt_parse_pagination_token')
