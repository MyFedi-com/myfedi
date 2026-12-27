"""A local community's appearance beyond its token set: the header style, the banner's description and focal point, the
order of the community page's sidebar boxes, and the page's default sort, layout and mode.

`Community.appearance` is JSON a moderator wrote through `with_look`, which checks every value; it is read through
`look_of`, which trusts nothing in it (a value no longer allowed reads as the default). Default sort and mode are
columns; the layout is the existing `default_layout`, which the classic page reads too.
"""
from __future__ import annotations

import app.sidebar as sidebar

HEADER_STYLES = ('banner', 'plain', 'compact')
# The actions box (search, membership, moderation links) is not listed: it always leads, as hiding it would hide the way
# back here.
SIDEBAR_BOXES = ('about_community', 'upcoming_events', 'related_communities', 'community_feeds', 'microblog_servers')
LIVE_BOX = 'live_feed'   # a reader's own optional box, never a community's to order
SORTS = ('hot', 'new', 'active', 'old', 'top_12h', 'top', 'top_1w', 'top_1m', 'top_1y', 'top_all')
LAYOUTS = ('', 'masonry', 'masonry_wide')
MODES = ('community', 'microblog', 'tube')
ALT_MAX = 500
DEFAULT_LOOK = {'header': 'banner', 'banner_alt': '', 'banner_decorative': False, 'banner_focus': [50, 50],
                'sidebar': ''}


def _focus(value) -> list[int] | None:
    """A focal point as [x, y] percentages, or None when `value` is not one."""
    if isinstance(value, (list, tuple)) and len(value) == 2 and \
            all(isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= 100 for n in value):
        return [value[0], value[1]]
    return None


def look_of(community) -> dict:
    """The community's appearance, every value checked again: anything unexpected reads as its default."""
    stored = community.appearance if isinstance(community.appearance, dict) else {}
    look = dict(DEFAULT_LOOK)
    if stored.get('header') in HEADER_STYLES:
        look['header'] = stored['header']
    if isinstance(stored.get('banner_alt'), str):
        look['banner_alt'] = stored['banner_alt'][:ALT_MAX]
    look['banner_decorative'] = stored.get('banner_decorative') is True
    look['banner_focus'] = _focus(stored.get('banner_focus')) or list(DEFAULT_LOOK['banner_focus'])
    if isinstance(stored.get('sidebar'), str):
        look['sidebar'] = stored['sidebar'][:400]
    return look


def with_look(community, **changes) -> dict:
    """The community's appearance with `changes`, each checked; ValueError names the first that is not allowed."""
    look = look_of(community)
    for key, value in changes.items():
        if key == 'header' and value not in HEADER_STYLES:
            raise ValueError('header')
        if key == 'banner_alt' and (not isinstance(value, str) or len(value) > ALT_MAX):
            raise ValueError('banner_alt')
        if key == 'banner_decorative' and not isinstance(value, bool):
            raise ValueError('banner_decorative')
        if key == 'banner_focus':
            value = _focus(value)
            if value is None:
                raise ValueError('banner_focus')
        if key == 'sidebar' and (not isinstance(value, str) or len(value) > 400):
            raise ValueError('sidebar')
        if key not in DEFAULT_LOOK:
            raise ValueError(key)
        look[key] = value
    return look


def sidebar_of(community) -> sidebar.Layout:
    """Every orderable box once, in the community's order, with whether it is shown; a box it never named is shown
    after the others, in its default place."""
    boxes = {}
    for item in look_of(community)['sidebar'].split(','):
        name = item.strip().removeprefix(sidebar.HIDDEN)
        if name in SIDEBAR_BOXES and name not in boxes:
            boxes[name] = not item.strip().startswith(sidebar.HIDDEN)
    for name in SIDEBAR_BOXES:
        boxes.setdefault(name, True)
    return list(boxes.items())


def sidebar_changed(community, op: str, name: str) -> str | None:
    """The stored order after button `op` ('up', 'down', 'toggle') on box `name`; None for a box or button that is
    not one."""
    if name not in SIDEBAR_BOXES:
        return None
    boxes = sidebar.changed(sidebar_of(community), op, name)
    return sidebar.stored(boxes) if boxes is not None else None


def shown_boxes(community, viewer=None) -> list[str]:
    """The boxes the community page shows, in order: the community's, or, for a viewer with their own arrangement of
    the community sidebar (/user/settings/sidebar), theirs. A box hidden by either stays hidden."""
    ours = sidebar_of(community)
    hidden = {name for name, shown in ours if not shown}
    own = sidebar.own_value(viewer, sidebar.COMMUNITY) if viewer is not None else None
    if own is None:
        extra = [LIVE_BOX] if viewer is not None and sidebar.shows_box(sidebar.COMMUNITY, LIVE_BOX) else []
        return [name for name, shown in ours if shown] + extra
    theirs = [(name, shown) for name, shown in sidebar.layout(own, sidebar.COMMUNITY)
              if name in SIDEBAR_BOXES or name == LIVE_BOX]
    hidden |= {name for name, shown in theirs if not shown}
    order = [name for name, _shown in theirs] + [name for name, _shown in ours if name not in dict(theirs)]
    return [name for name in order if name not in hidden]


def default_sort(community) -> str | None:
    """The sort the community page opens in, or None for the reader's own; a stored value no longer offered is None."""
    return community.default_sort if community.default_sort in SORTS else None


def default_mode(community) -> str | None:
    """The mode the community page opens in, or None for the reader's own; a stored value no longer offered is None."""
    return community.default_mode if community.default_mode in MODES else None
