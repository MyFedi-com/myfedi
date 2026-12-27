"""`GET /c2s/video/<post id>/<reader id>.<expires>.<signature>`: a reader plays the copy of another server's video.

Only at an address this server gave the reader (app.video_copy.address), before it expires, so it is not an open proxy
and is of no use to anyone the reader does not give it to; the reader must still be one who could sign in (the token
gate's usable_user) and be allowed to read the post.

A ready copy answers with an empty body and `X-Accel-Redirect` naming its file, which the web server serves itself
(Range, ETag), so no web worker streams the video, and counts as a play (its mtime, at most once an hour). No copy yet,
or one made from another url than the post's now (deleted here): one is queued (one per post) and the answer is 503 with
`Retry-After`. A copy refused or failed within the hour, or a store that cannot answer: 404.

The signature is never logged.
"""
import contextlib
import os
import time

from flask import Blueprint, Response, abort

from app.activitypub.c2s_reading import seen_post
from app.extensions import db
from app.models import User
from app.oauth_server.tokens import usable_user
from app.onion_media_fill import is_banned
from app.onion_media_routes import RETRY_AV, SANDBOX, TOUCH_AFTER
from app.video_copy import copy_dir, copy_path, drop, is_copyable, is_current, is_dead, reader_of
from app.video_copy_fill import queue_copy

bp = Blueprint('c2s_video', __name__)
ACCEL_STORE = 'video_copies'   # tells the web server which directory X-Accel-Redirect names a file in (Caddyfile)


@bp.route('/c2s/video/<int:post_id>/<sig>', methods=['GET'])   # HEAD too, as Flask answers it for a GET
def c2s_video(post_id, sig):
    """Hand the copy to the web server, or queue one and say when to ask again. Every refusal is the same 404."""
    directory = copy_dir()
    if directory is None or not directory.is_dir():   # the feature is off, or its volume is not mounted
        abort(404)
    reader_id = reader_of(post_id, sig)
    if reader_id is None:
        abort(404)
    reader = db.session.get(User, reader_id)
    if not usable_user(reader):   # one the token gate would refuse: gone, banned, sign-in off, lapsed, not yet joined
        abort(404)
    post = seen_post(reader, post_id)   # what the C2S reads let the reader open
    if not is_copyable(post) or is_banned(post.url):
        abort(404)
    path = copy_path(directory, post_id)
    try:
        played = path.stat().st_mtime
    except OSError:   # none yet, or the volume is locked
        played = None
    if played is not None and not is_current(directory, post):   # made from the url the post had before
        with contextlib.suppress(OSError):
            drop(directory, post_id)
        played = None
    if played is None:
        if is_dead(post_id) or not queue_copy(post_id):   # refused or failed within the hour, or the store is down
            abort(404)
        return Response('', status=503, mimetype='text/plain', headers={'Retry-After': str(RETRY_AV)})
    if time.time() - played > TOUCH_AFTER:
        with contextlib.suppress(OSError):   # evicted since it was found: the web server answers 404
            os.utime(path)                   # the play that keeps it
    return Response(status=200, mimetype='application/octet-stream',
                    headers={'X-Accel-Redirect': '/' + path.name, 'X-Accel-Store': ACCEL_STORE,
                             'X-Content-Type-Options': 'nosniff',
                             'Content-Security-Policy': SANDBOX})
