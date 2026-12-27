"""Subscription levels: what a member's own home feed draws from each community they joined.

Front page (0) is the Joined feed; Quiet (1) is the Quiet view instead; Saved (2) is neither, so the community is only
on its own page and in the Communities list. Membership, federation, notifications and moderation are the same at every
level. The ActivityPub client API's joined feed follows the front page too; the other APIs and RSS feeds ignore it.
"""
from __future__ import annotations

from flask_babel import lazy_gettext as _l
from flask_login import current_user
from sqlalchemy import func

from app.extensions import db
from app.models import Community, CommunityMember

FRONT_PAGE = 0
QUIET = 1
SAVED = 2
LEVELS = (FRONT_PAGE, QUIET, SAVED)

NAMES = {FRONT_PAGE: _l('Front page'), QUIET: _l('Quiet'), SAVED: _l('Saved')}
MEANINGS = {FRONT_PAGE: _l('Its posts are in your Joined feed.'),
            QUIET: _l('Its posts are in your Quiet view, not in Joined.'),
            SAVED: _l('Its posts are in neither: visit the community to read it.')}

_PG_INT_MAX = 2 ** 31 - 1


def parse_level(value) -> int | None:
    """A posted level as one of LEVELS, or None."""
    try:
        level = int(value)
    except (TypeError, ValueError):
        return None
    return level if level in LEVELS else None


def membership(user_id: int, community_id: int) -> CommunityMember | None:
    """The member's row for a community they belong to and are not banned from, else None."""
    if not 0 < community_id <= _PG_INT_MAX:
        return None
    return db.session.query(CommunityMember).filter_by(user_id=user_id, community_id=community_id,
                                                         is_banned=False).first()


def feed_level(community_id: int) -> int | None:
    """The signed-in viewer's level for a community, or None when they are not a member (or signed out)."""
    if not current_user.is_authenticated or community_id is None:
        return None
    row = membership(current_user.id, community_id)
    return row.feed_level if row else None


def set_level(user_id: int, community_id: int, level: int) -> CommunityMember | None:
    """Set a member's level for a community; None, and nothing changed, when they are not a member."""
    row = membership(user_id, community_id)
    if row is None:
        return None
    row.feed_level = level
    db.session.commit()
    return row


def has_quiet(user_id: int) -> bool:
    """Whether the member has a Quiet community, so the home page offers the Quiet view."""
    return db.session.query(CommunityMember.community_id).filter_by(
        user_id=user_id, is_banned=False, feed_level=QUIET).first() is not None


def memberships(user_id: int) -> list[tuple[Community, int]]:
    """Every community the member belongs to (and is not banned from), by name, with its level."""
    rows = db.session.query(Community, CommunityMember.feed_level).join(
        CommunityMember, CommunityMember.community_id == Community.id).filter(
        CommunityMember.user_id == user_id, CommunityMember.is_banned.is_(False)).order_by(
        func.lower(Community.title), Community.id).all()
    return [(community, level) for community, level in rows]
