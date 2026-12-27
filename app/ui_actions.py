"""Actions that work without JavaScript.

A vote, a bookmark or a notification toggle is an htmx POST that answers with a fragment to swap in. A modern page puts
each of those buttons in a real form, so with scripts off the browser posts the same form to the same route and would be
shown that bare fragment as a page. `fragment_or_back` sends it back to the page it came from instead.

Opt-in: the modern form carries a hidden `FIELD`, and only a POST with that field and without `HX-Request` is sent back.
htmx submits the field too, with its header, and gets the fragment; classic pages and every other client never send the
field. Only the answer's shape changes, never what the route decides, and a redirect or an error from the route passes
through as it is. The way back is `back()`, which follows the Referer only when it is on this site.
"""
from __future__ import annotations

from functools import wraps
from typing import Callable

from flask import make_response, request

from app.utils import back


FIELD = 'back'   # <input type="hidden" name="back" value="1"> in a modern action form


def fragment_or_back(default: str | Callable[..., str] = '/'):
    """Decorate a POST view that answers htmx with a fragment. `default` is where to go when the browser sent no
    usable Referer: a URL, or a function of the view's URL arguments that returns one."""
    def decorate(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            response = make_response(view(*args, **kwargs))
            if request.method != 'POST' or request.headers.get('HX-Request') or request.form.get(FIELD) != '1' \
                    or response.status_code != 200 or response.mimetype != 'text/html':
                return response
            return back(default(**kwargs) if callable(default) else default)
        return wrapper
    return decorate


def to_post(post_id: int, **_ignored) -> str:
    """The way back from an action on a post, for `fragment_or_back`."""
    return f'/post/{post_id}'


def to_comment(comment_id: int, **_ignored) -> str:
    """The way back from an action on a comment."""
    return f'/comment/{comment_id}'


def to_reply(post_reply_id: int, **_ignored) -> str:
    """As `to_comment`, for the routes that name their argument `post_reply_id`."""
    return f'/comment/{post_reply_id}'


def to_community(community_id: int, **_ignored) -> str:
    """The way back from an action on a community."""
    return f'/community/{community_id}'


def to_topic(topic_id: int, **_ignored) -> str:
    """The way back from an action on a topic: the list of topics."""
    return '/topics'


def to_feed(feed_id: int, **_ignored) -> str:
    """The way back from an action on a feed: the list of feeds."""
    return '/feeds'


def to_user(user_id: int, **_ignored) -> str:
    """The way back from an action on a person."""
    return f'/user/{user_id}'
