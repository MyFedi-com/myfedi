"""Live in Microblog mode's timelines: new posts arrive at the top of Following, This server and Federated without a
reload.

Nothing here is a second Live. Following is the home page's Subscribed tab Live (main.home_live_posts), This server and
Federated are the microblogs community's (community.live_posts_fragment): their availability rules, fragment routes, SSE
feed keys and live_feed.js. A modern timeline asks those routes with `?timeline=<tab>` and the modern page header; they
then answer with the tab's own entries: This server and Federated filter the posts the route found through the tab's
query (app.reads.timeline.live), Following runs its own, for replies too. Any other request gets the classic fragment.
"""
from __future__ import annotations

import re

from flask import abort, make_response, request, url_for
from flask_login import current_user

from app import ui
from app.extensions import db
from app.community.live import LIVE_LIMIT, LIVE_WINDOW, home_live_available, live_available
from app.models import Community
from app.reads import timeline
from app.utils import (community_membership_private, recently_upvoted_post_replies, recently_upvoted_posts,
                       render_template, user_filters_home, utcnow)

PARAM = 'timeline'
ITEM = 'm-timeline-entry'   # the class of an entry's list item (ui/modern/_components/note.html), live_feed.js's item
FOLLOWING_KEY = 'microblog'  # the SSE feed a microblog post or reply wakes (app.community.live)
# Following's cursor: the newest post id and reply id the viewer was shown. ASCII digits only, each a Postgres integer.
_FOLLOWING_CURSOR = re.compile(r'([0-9]{1,10})\.([0-9]{1,10})')
_ID_MAX = 2 ** 31 - 1


def asked(*tabs: str) -> str | None:
    """The tab a modern timeline asks a Live fragment route for, when it is one of the route's `tabs`, else None: a
    modern viewer's modern page (its header, sent by live_feed.js), never a classic page or a classic viewer."""
    tab = request.args.get(PARAM)
    if tab in tabs and request.headers.get(ui.PAGE_HEADER) == ui.MODERN and ui.is_modern():
        return tab
    return None


def fragment(tab: str, post_ids, cursor: int):
    """This server's or Federated's Live fragment: those of `post_ids` the tab lists for the viewer, newest first. The
    cursor is the route's, past every post it found, so one the tab leaves out is not asked for again."""
    return _entries(timeline.live(current_user, tab, post_ids), cursor)


def following_after(raw) -> tuple[int, int] | None:
    """Following's cursor from the request, `<post id>.<reply id>`, else None."""
    found = _FOLLOWING_CURSOR.fullmatch(raw or '')
    if found is None or int(found[1]) > _ID_MAX or int(found[2]) > _ID_MAX:
        return None
    return int(found[1]), int(found[2])


def following_fragment():
    """Following's Live fragment: the posts and replies its page lists, newer than the cursor, as entries; 204 when
    there are none. Its own queries, not the Subscribed tab's, as replies have no classic Live to borrow."""
    after = following_after(request.args.get('after'))
    if after is None:
        abort(400)
    entries, cursor = timeline.live_following(current_user, after, utcnow() - LIVE_WINDOW, LIVE_LIMIT)
    if cursor == after:
        return '', 204
    return _entries(entries, f'{cursor[0]}.{cursor[1]}')


def _entries(entries, cursor):
    """A Live fragment: the entries, with the cursor to ask for the next ones by in `X-Live-Cursor`."""
    response = make_response(render_template(
        'timeline/_live_entries.html', entries=entries,
        thread_lengths=timeline.thread_lengths([entry.post for entry in entries], current_user.id),
        recently_upvoted=sorted(recently_upvoted_posts(current_user.id)),
        recently_upvoted_replies=sorted(recently_upvoted_post_replies(current_user.id)),
        content_filters=user_filters_home(current_user.id)))
    response.headers['X-Live-Cursor'] = str(cursor)
    return response


def page_context(tab: str, first_page: bool, entries) -> dict:
    """What a timeline page needs for Live: `live_button` when the tab's first page may be live (classic's rule for the
    page it maps to), and `live` when this page is, asked with `?live=1`; then the list's fragment URL, cursor (the
    newest post on the page) and SSE feed key."""
    if tab == 'following':
        def available(first):
            return home_live_available(current_user, 'subscribed', 0 if first else 1, '')
        posts_url = url_for('main.home_live_posts', view_filter='subscribed', timeline=tab)
        key = FOLLOWING_KEY
    else:                    # which refuses a private one's outsiders (visible_community_or_abort)
        community_ids = timeline._microblogs_ids()
        community = db.session.get(Community, community_ids[0]) if community_ids else None

        def available(first):
            return community is not None and live_available(community, current_user, 'posts', 1 if first else 2) and \
                not (community.private and community.id not in community_membership_private(current_user.get_id()))
        posts_url = url_for('community.live_posts_fragment', actor=community.link(), timeline=tab) \
            if community is not None else ''
        key = 'microblog'   # every domain's microblogs community wakes it (community.live.live_feed_key)
    live = request.args.get('live') == '1' and available(first_page)
    if not live:
        cursor = 0
    elif tab == 'following':   # its newest post and reply: replies arrive too
        cursor = '{}.{}'.format(*timeline.following_cursor(current_user))
    else:
        cursor = max((entry.post.id for entry in entries), default=0)
    return dict(live_button=available(True), live=live, live_item=ITEM, live_posts_url=posts_url, live_key=key,
                live_cursor=cursor)
