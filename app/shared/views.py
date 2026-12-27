"""A video's views, counted as PeerTube counts them with its defaults: a viewer is counted once in a window
(`views.videos.view_expiration`, an hour) once they have watched `count_view_after` (ten seconds), or the whole of a
shorter video.

Inflation: only a signed-in viewer is counted (an account, not an address, is what a window is kept for, so nobody
signed out writes anything), never the video's own author, and once a window however often the app reports. Privacy:
what a window keeps is a keyed digest of the video and the viewer (HMAC-SHA-256 under the app's secret key), expiring
with it, so neither is in it and nothing lists who watched what; the count is all that is stored. A post's count is
its views here: other servers' views are not taken, and none are sent.
"""
import hashlib
import hmac

from flask import current_app
from sqlalchemy import update

import app.extensions as app_pkg
from app.extensions import db
from app.models import Post, User

COUNT_AFTER = 10   # seconds, PeerTube's views.videos.count_view_after
WINDOW = 3600      # seconds, PeerTube's views.videos.view_expiration
KEY_PREFIX = 'video_view:'


def app_redis():
    """The app's Redis, looked up at each call because create_app rebinds it."""
    return app_pkg.redis_client


def window_key(post_id: int, viewer_id: int) -> str:
    """The Redis key of one viewer's window on one video: a keyed digest, so that it names neither."""
    secret = str(current_app.config['SECRET_KEY']).encode()
    return KEY_PREFIX + hmac.new(secret, f'{post_id}:{viewer_id}'.encode(), hashlib.sha256).hexdigest()


def redis_keys() -> list:
    """The windows open now (for the tests: nothing in them names anyone)."""
    return list(app_redis().scan_iter(match=KEY_PREFIX + '*'))


def watched_enough(seconds: int, duration: int | None) -> bool:
    """Whether a report at `seconds` into the video is enough for a view: COUNT_AFTER, or all of a shorter one."""
    return seconds >= (min(COUNT_AFTER, duration) if duration else COUNT_AFTER)


def _add_one(post_id: int) -> None:
    """One more view, added in SQL so that two at once both count."""
    db.session.execute(update(Post).where(Post.id == post_id).values(view_count=Post.view_count + 1))
    db.session.commit()


def count_view(post: Post, viewer: User | None, seconds: int, duration: int | None) -> None:
    """Count `viewer`'s view of `post`, at `seconds` into it, if it is one to count. The caller found the post readable
    to them."""
    if viewer is None or viewer.id == post.user_id or not watched_enough(seconds, duration):
        return
    if app_redis().set(window_key(post.id, viewer.id), 1, nx=True, ex=WINDOW):
        _add_one(post.id)
