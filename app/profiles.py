"""Profile customization: the limits, the profile's style, field links, pins and the featured section, read for a
viewer.

What a person sets here is checked on the way in; a remote person's fields are kept as their server sent them. Pins and
featured items are read again for each viewer, so a post since hidden, a community since made private or a feed since
locked never shows through a profile.
"""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit

from markupsafe import Markup, escape

from app.extensions import db
from app.constants import POST_STATUS_PUBLISHED, VISIBILITY_PUBLIC
from app.models import Community, Feed, Post, ProfileFeature, ProfilePin
from app.visibility import can_view, post_withheld_from_peers
from app.models import User
import app.utils as utils_mod
import app.local_only as local_only
from app.models import UserExtraField

PINS_MAX = 5         # as Mastodon's
FIELDS_MAX = 4       # as Mastodon's
FEATURES_MAX = 12
LABEL_MAX = 255
VALUE_MAX = 1024
TITLE_MAX = 255
LAYOUTS = ('feed', 'grid', 'media')
SHAPES = ('circle', 'rounded', 'square')
FEATURE_KINDS = ('heading', 'post', 'community', 'feed', 'link')
DEFAULT_STYLE = {'layout': 'feed', 'avatar_shape': 'circle', 'avatar_focus': [50, 50], 'banner_focus': [50, 50],
                 'banner_alt': ''}

_MARKDOWN_LINK = re.compile(r'^\[([^\[\]]{1,200})\]\((https?://[^\s()<>]{1,900})\)$')
_BARE_LINK = re.compile(r'^https?://[^\s<>"]{1,1000}$')


def _focus(value) -> list[int]:
    """A focal point as [x, y] in percent, or the centre for anything that is not one."""
    if (isinstance(value, list) and len(value) == 2 and
            all(type(part) is int and 0 <= part <= 100 for part in value)):
        return list(value)
    return [50, 50]


def style_of(user) -> dict:
    """The profile's style, each value checked: anything else in the column reads as the default."""
    stored = user.profile_style if isinstance(user.profile_style, dict) else {}
    alt = stored.get('banner_alt')
    return {'layout': stored.get('layout') if stored.get('layout') in LAYOUTS else 'feed',
            'avatar_shape': stored.get('avatar_shape') if stored.get('avatar_shape') in SHAPES else 'circle',
            'avatar_focus': _focus(stored.get('avatar_focus')), 'banner_focus': _focus(stored.get('banner_focus')),
            'banner_alt': alt[:500] if isinstance(alt, str) else ''}


def with_style(user, **changes) -> None:
    """Set the style with `changes`, each checked (ValueError on one that is not allowed). The caller commits."""
    style = style_of(user)
    for name, value in changes.items():
        if name == 'layout' and value in LAYOUTS or name == 'avatar_shape' and value in SHAPES:
            style[name] = value
        elif name in ('avatar_focus', 'banner_focus') and _focus(value) == list(value or []):
            style[name] = list(value)
        elif name == 'banner_alt' and isinstance(value, str) and len(value) <= 500:
            style[name] = value.strip()
        else:
            raise ValueError(name)
    user.profile_style = style


def layout_for(owner, viewer) -> str:
    """The layout the viewer sees `owner`'s profile in: their own override, else the owner's choice."""
    chosen = getattr(viewer, 'profiles_layout', '') if viewer is not None and viewer.is_authenticated else ''
    return chosen if chosen in LAYOUTS else style_of(owner)['layout']


def _plain_url(href: str) -> bool:
    """An http(s) URL that is what it looks like: ASCII only (no look-alike or invisible characters), no user:password@
    before the host, and a host. Browsers and urlsplit can read a URL differently, which would let a link show one host
    and go to another.
    """
    if not href.isascii() or any(unicodedata.category(char) == 'Cf' for char in href):
        return False
    try:
        parts = urlsplit(href)
    except ValueError:
        return False
    try:
        parts.port   # a port past 65535 or not a number raises here, not later
    except ValueError:
        return False
    return parts.scheme in ('http', 'https') and bool(parts.hostname) and parts.username is None and \
        parts.password is None and '@' not in parts.netloc


def field_link(value: str | None):
    """A field's link as (href, text): a Markdown link, or a bare http(s) URL that is plainly what it looks like;
    None for text."""
    value = (value or '').strip()
    if (match := _MARKDOWN_LINK.fullmatch(value)) is not None:
        return (match.group(2), match.group(1)) if _plain_url(match.group(2)) else None
    if _BARE_LINK.fullmatch(value) and _plain_url(value):
        return value, value.split('://', 1)[1].rstrip('/')
    return None


def shows_its_address(link) -> bool:
    """Whether a field link's visible text is its own address (a bare URL, or a Markdown link whose text is the URL's
    host and path): only such a link may be verified, or "[bank.example](https://mine.example)" would show a check
    beside a name it does not go to.
    """
    href, text = link
    try:
        parts = urlsplit(href)
        port = parts.port
    except ValueError:
        return False
    host = f"{parts.hostname}{f':{port}' if port else ''}".lower()
    path = parts.path.rstrip('/')
    shown = text.strip().rstrip('/')
    if '://' in shown:
        scheme, _, shown = shown.partition('://')
        if scheme.lower() != parts.scheme:
            return False
    shown_host, slash, shown_path = shown.partition('/')
    # the host in any case; the path exactly, as a server may tell /Bob from /bob
    return shown_host.lower() == host and (slash + shown_path) == path


def field_html(value: str | None) -> Markup:
    """A field's value as HTML, as Mastodon writes and reads it: a link with rel="me", else escaped text."""
    link = field_link(value)
    if link is None:
        return Markup(escape(value or ''))
    href, text = link
    return Markup(f'<a href="{escape(href)}" rel="me nofollow noopener noreferrer" target="_blank">{escape(text)}</a>')


def pinnable(post, user) -> bool:
    """Whether `user` may pin `post`: their own, not deleted, and what their outbox would list (user_outbox_rows):
    public (an unlisted post must not be republished to Public, which the featured collection's objects are addressed
    to), published, served to other servers at all (not local-only, nor in a local-only or private community), and not
    in a banned community.
    """
    return (post is not None and post.user_id == user.id and not post.deleted and
            post.visibility == VISIBILITY_PUBLIC and post_withheld_from_peers(post) is None and
            post.community is not None and not post.community.banned)


def lock_person(user) -> None:
    """Lock the person's row until the transaction ends, so two requests counting their pins or featured items
    against a cap take turns."""
    db.session.query(User.id).filter(User.id == user.id).with_for_update().one()


def pins_of(user) -> list[ProfilePin]:
    """The person's pins in their order, seen or not: to show them to somebody, use `pinned_posts_for`."""
    return ProfilePin.query.filter_by(user_id=user.id).order_by(ProfilePin.position, ProfilePin.id).limit(PINS_MAX).all()


def shown_to(post, viewer) -> bool:
    """Whether a post a profile names (a pin, a featured post) may be shown to the viewer: published, not deleted,
    visible to them, not hidden on this domain, and not a private community's unless they are a member."""
    viewer_id = viewer.get_id() if viewer is not None and viewer.is_authenticated else None
    community = post.community if post is not None else None
    return (post is not None and community is not None and not post.deleted and
            post.status >= POST_STATUS_PUBLISHED and not community.banned and can_view(post, viewer_id) and
            not local_only.hidden_here(post, viewer_id is not None) and not local_only.switched_off(post, viewer_id) and
            not (community.private and not (viewer_id and community.is_member(viewer))))


def pinned_posts_for(user, viewer) -> list[Post]:
    """The pinned posts the viewer may see, in the owner's order."""
    posts = (db.session.get(Post, pin.post_id) for pin in pins_of(user))
    return [post for post in posts if shown_to(post, viewer)]


def renumber(rows) -> None:
    """Number the rows' positions as they are ordered now."""
    for position, row in enumerate(rows):
        row.position = position


def move(rows: list, row_id: int, step: int) -> bool:
    """Move the row `row_id` one place up (-1) or down (1) among `rows`, already in order. False when it is not there or
    is at that end already. The caller commits.
    """
    index = next((i for i, row in enumerate(rows) if row.id == row_id), None)
    if index is None or not 0 <= index + step < len(rows):
        return False
    rows[index], rows[index + step] = rows[index + step], rows[index]
    renumber(rows)
    return True


def features_of(user) -> list[ProfileFeature]:
    """The person's featured items in their order, seen or not: to show them to somebody, use `features_for`."""
    return ProfileFeature.query.filter_by(user_id=user.id).order_by(ProfileFeature.position, ProfileFeature.id) \
        .limit(FEATURES_MAX).all()


def visible_target(kind: str, target, viewer) -> bool:
    """Whether a featured post, community or feed may be named to the viewer: the one test for adding an item, for
    listing it on its owner's edit page and for showing it on the profile, so none of them reveals a private community
    or feed by its name or title.
    """
    viewer_id = viewer.get_id() if viewer is not None and viewer.is_authenticated else None
    if target is None:
        return False
    if kind == 'post':
        return shown_to(target, viewer)
    if kind == 'community':
        return not (target.banned or local_only.hidden_here(target, viewer_id is not None) or
                    local_only.switched_off(target) or
                    (target.private and not (viewer_id and target.is_member(viewer))))   # as moderates_hidden_from
    if kind == 'feed':
        return utils_mod.feed_readable_by(target, viewer_id) and \
            not local_only.hidden_here(target, viewer_id is not None) and not local_only.switched_off(target)
    return False


def features_for(user, viewer) -> list[dict]:
    """The featured items the viewer may see, in order: {'kind', 'title', 'post'|'community'|'feed'|'url'}. A target
    since gone or hidden from the viewer is left out; a heading with nothing after it before the next is too."""
    models = {'post': Post, 'community': Community, 'feed': Feed}
    shown = []
    for item in features_of(user):
        entry = {'kind': item.kind, 'title': item.title or ''}
        if item.kind == 'heading':
            shown.append(entry)
        elif item.kind == 'link':
            if field_link(item.url) is not None:
                shown.append(dict(entry, url=item.url))
        elif item.kind in models:
            target = db.session.get(models[item.kind], item.target_id) if item.target_id else None
            if visible_target(item.kind, target, viewer):
                shown.append(dict(entry, **{item.kind: target}))
    return [entry for index, entry in enumerate(shown)
            if entry['kind'] != 'heading' or (index + 1 < len(shown) and shown[index + 1]['kind'] != 'heading')]


PROFILE_KEYS = ('display_name', 'bio', 'avatar', 'cover', 'extra_fields', 'bot', 'searchable', 'indexable',
                'accept_private_messages')   # the alpha API's names for what the actor document carries


def received_fields(user, pairs) -> bool:
    """A remote person's fields as their server sent them (`pairs` of label and text, in order), kept where a field's
    text is unchanged so its check stands; answers whether a new field holds a link, which asks for a check.
    """
    kept = {}
    for field in list(user.extra_fields):
        kept.setdefault(field.text, []).append(field)
    fields, changed = [], False
    for position, (label, text) in enumerate(pairs):
        if kept.get(text):
            field = kept[text].pop(0)
            field.label, field.position = label, position
        else:
            field = UserExtraField(label=label, text=text, position=position)
            changed = changed or field_link(text) is not None
        fields.append(field)
    user.extra_fields = fields
    return changed
