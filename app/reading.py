"""Calm reading (spec 2026-12-17-calm-reading-design.md): the modern UI as a menu of things to read, not a list of
jobs. What the pages need: where "You're caught up" goes (§3), the notification badge (§5), what a shared link names
(§6) and the reader's reading style (§8). Subscription levels (§4) are in app/feed_levels.py."""
from __future__ import annotations

from datetime import datetime
from typing import Callable, Iterable, TypeVar

from flask import request
from flask_login import current_user

from app.extensions import db
from app.constants import NOTIF_COMMUNITY, NOTIF_FEED, NOTIF_TOPIC, NOTIF_USER
from app.hidden_routes import hidden_unread, hides_anything_here, unread_shown
from app.models import Notification
from app.utils import utcnow

T = TypeVar('T')

# The reading styles (§8): standard is as before; calm has no Live and starts the home page's side cards closed
READING_STYLES = ('standard', 'calm')


def calm_reading() -> bool:
    """Whether the signed-in viewer chose the calm reading style."""
    return current_user.is_authenticated and current_user.reading_style == 'calm'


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


# New posts from the bells a member rang: a person's, a community's, a topic's, a feed's. Not aimed at them (§5)
SUBSCRIPTION_NOTIFS = (NOTIF_USER, NOTIF_COMMUNITY, NOTIF_TOPIC, NOTIF_FEED)


def notification_badge(user) -> tuple[int, bool]:
    """The rail's Notifications badge (§5): (the number of unread notifications aimed at the member, whether unread
    subscription notifications are waiting too). Both leave out the notifications hidden on this domain, as
    `unread_shown` does. One count query, and only when something is unread; computed once per request."""
    unread = unread_shown(user)
    if not unread:
        return 0, False
    cache = request.__dict__.setdefault('_notification_badge', {})
    if (user.id, unread) not in cache:
        subscriptions = db.session.query(Notification.id).filter(
            Notification.user_id == user.id, Notification.read.is_(False),
            Notification.notif_type.in_(SUBSCRIPTION_NOTIFS)).count()
        if subscriptions and hides_anything_here():
            subscriptions -= sum(count for (notif_type, _subtype), count in hidden_unread(user.id).items()
                                 if notif_type in SUBSCRIPTION_NOTIFS)
        subscriptions = max(subscriptions, 0)
        cache[(user.id, unread)] = (max(unread - subscriptions, 0), subscriptions > 0)
    return cache[(user.id, unread)]
