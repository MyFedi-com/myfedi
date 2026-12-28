"""Who may read what is posted in a private community (`Community.private`): its members alone, wherever a post, a comment
or a title is listed, opened, acted on or notified of. app.visibility decides the other half, a post's own audience.
"""
from flask_babel import _
from sqlalchemy import or_, select

from app.models import Community
from app.utils import community_membership_private
from app.visibility import can_view, post_title_for


def in_readable_community_clause(model, viewer_id: int | None):
    """A filter that keeps the rows of `model` (Post, PostReply, or ModLog for the entries about one) that are not in a private community the viewer (None:
    nobody signed in) is no member of. For any list that gathers rows from several communities; for one row ask
    `can_read`."""
    unjoined = select(Community.id).where(Community.private.is_(True))
    if viewer_id:
        unjoined = unjoined.where(Community.id.not_in(community_membership_private(viewer_id)))
    return or_(model.community_id.is_(None), model.community_id.not_in(unjoined))


def may_read_community(community: Community | None, viewer_id: int | None) -> bool:
    """Whether the viewer (None: nobody signed in) may see what is posted in `community`: a private one is its members'
    alone, and a banned member is no member. No role is exempt."""
    if community is None or not community.private:
        return True
    return bool(viewer_id) and community.id in community_membership_private(viewer_id)


def can_read(obj, viewer_id: int | None) -> bool:
    """Whether the viewer may be shown or told of one Post or PostReply: its own audience (`can_view`) and its
    community's (`may_read_community`). Ask it before an action or a notification that would carry the content."""
    return can_view(obj, viewer_id) and may_read_community(obj.community, viewer_id)


def readable_title(post, viewer_id: int | None) -> str:
    """A post's title as a notification, reminder, subscription name or page title tells it to `viewer_id`: someone who
    may not read the post learns that one exists, not what it is called."""
    if not may_read_community(post.community, viewer_id):
        return _('a private post')
    return post_title_for(post, viewer_id)
