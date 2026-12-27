"""Property checks for the sidebars' box order (app/sidebar.py) and the buttons that change it.

The stored order is read whenever a sidebar is drawn, so whatever is in the column must read as a usable order. A
button's value is posted form text, for the admin's order and for a user's own. No database and no network.
"""

from app.admin.sidebar_routes import apply_action
from app.sidebar import BOXES, layout, personal_layout, stored
from app.user.sidebar_routes import apply_action as apply_user_action
from tests.fuzz.targets._target import Target
from tests.fuzz.targets.signatures import _fields, _text

MAX_INPUT = 4096


def _usable(value: str, area: str) -> None:
    """Assert `value` reads as every box of the sidebar once, in an order that stores and reads back unchanged."""
    boxes = layout(value, area)
    assert sorted(name for name, _shown in boxes) == sorted(BOXES[area]), f'{value!r} read as {boxes!r}'
    assert all(isinstance(shown, bool) for _name, shown in boxes)
    assert layout(stored(boxes), area) == boxes, f'{boxes!r} does not read back as itself'


def check_sidebar_layout(data: bytes) -> None:
    """Any text at all reads as a usable order for each sidebar."""
    value = _text(data[:MAX_INPUT])
    for area in BOXES:
        _usable(value, area)


def check_sidebar_action(data: bytes) -> None:
    """A posted button is refused or changes only the sidebar it names; only a reset clears an order."""
    home, community, action = (_text(field) for field in _fields(data[:MAX_INPUT], 3))
    values = {'home': home, 'community': community}
    result = apply_action(values, values, action)
    if result is None:
        return
    assert set(result) == set(BOXES)
    changed = [area for area in BOXES if result[area] != values[area]]
    assert len(changed) <= 1, f'{action!r} changed {changed!r}'
    for area in BOXES:
        if result[area] is None:
            assert action == f'reset:{area}', f'{action!r} cleared {area}'
        elif area in changed:
            _usable(result[area], area)


def check_sidebar_user_action(data: bytes) -> None:
    """The same over a user's own order, with a random part of each sidebar's boxes offered to them."""
    home, community, action, picks = (_text(field) for field in _fields(data[:MAX_INPUT], 4))
    values = {'home': home or None, 'community': community or None}
    offered = {area: [(name, ord(picks[index]) % 4 != 1) for index, name in enumerate(BOXES[area])
                      if index < len(picks) and ord(picks[index]) % 2] for area in BOXES}
    result = apply_user_action(values, offered, action)
    if result is None:
        return
    changed = [area for area in BOXES if result[area] != values[area]]
    assert len(changed) <= 1, f'{action!r} changed {changed!r}'
    for area in BOXES:
        if result[area] is None:
            assert values[area] is None or action == f'reset:{area}', f'{action!r} cleared {area}'
        elif area in changed:
            boxes = personal_layout(result[area], area, offered[area])
            assert sorted(name for name, _shown in boxes) == sorted(dict(offered[area])), \
                f'{result[area]!r} read as {boxes!r}'


TARGETS = [
    Target(name='sidebar_layout', check=check_sidebar_layout, surface='sidebar', budget_ms=None, needs_app=False),
    Target(name='sidebar_action', check=check_sidebar_action, surface='sidebar', budget_ms=None, needs_app=False),
    Target(name='sidebar_user_action', check=check_sidebar_user_action, surface='sidebar', budget_ms=None,
           needs_app=False),
]
