"""Calm reading (spec 2026-12-17-calm-reading-design.md): the modern UI as a menu of things to read, not a list of
jobs. What the pages need: where "You're caught up" goes (§3), the notification badge (§5), what a shared link names
(§6) and the reader's reading style (§8). Subscription levels (§4) are in app/feed_levels.py."""
from __future__ import annotations

from datetime import datetime
from typing import Callable, Iterable, TypeVar

from flask_login import current_user

from app import db
from app.utils import utcnow

T = TypeVar('T')

# The home views whose New list marks where new ends (§3): the member's own feeds, not the site-wide ones
CAUGHT_UP_VIEWS = ('subscribed', 'quiet')


def caught_up_index(items: Iterable[T], seen: datetime | None, when: Callable[[T], datetime | None]) -> int | None:
    """The index of the first of `items` (newest first) from no later than `seen`: where "You're caught up" goes.
    None when nothing was seen yet or every item is newer."""
    if seen is None:
        return None
    return next((index for index, item in enumerate(items) if (when(item) or seen) <= seen), None)


def home_caught_up(posts: list, sort: str, view_filter: str, page: int, live: bool) -> tuple[int | None, datetime | None]:
    """For the home page: where its divider goes among `posts` and the visit it counts from, and the viewer's visit
    recorded as now. Only for a signed-in viewer on the first page of a member's own view sorted by New (§3); (None,
    None) and nothing recorded otherwise."""
    if not current_user.is_authenticated or sort != 'new' or live or page != 0 or view_filter not in CAUGHT_UP_VIEWS:
        return None, None
    seen = current_user.home_seen_at
    index = caught_up_index(posts, seen, lambda post: post.posted_at)
    current_user.home_seen_at = utcnow()
    db.session.commit()
    return index, seen if index is not None else None
