"""Whether a viewer may open a post or comment through the Mastodon-style APIs: on its own, below
app.mastodon.timelines and app.mastodon.statuses, so a module can ask without importing either."""
from app.extensions import db
from app.local_only import hidden_here, switched_off
from app.models import Community, Post
from app.reads import post as reads_post
from app.reads.viewer import Restrictions
from app.visibility import can_view


def readable(row, viewer_id: int | None, moderating: bool = False) -> bool:
    """Whether the viewer may open this post or comment: not deleted, not hidden here, published (or theirs to see
    unpublished, as the web shows it), visible to them, and not in a private community they do not belong to (the read
    layer's refusals; refused and absent are one answer). With `moderating`, a moderator's or an admin's view of what they
    act on, the domain's NSFW and NSFL switches do not refuse it."""
    if row is None or row.deleted:
        return False
    return _open_to(row, viewer_id, moderating)


def archived_readable(row, viewer_id: int | None) -> bool:
    """Whether `row` is a post its author, the viewer, deleted themselves (Pixelfed's archive,
    app.mastodon.pixelfed_own), readable to them as it would be undeleted: hidden here, unpublished and private
    communities refuse it as `readable` does. A moderator's removal is not the author's to see or undo."""
    if viewer_id is None or not isinstance(row, Post) or not row.deleted or row.user_id != viewer_id or \
            row.deleted_by != viewer_id:
        return False
    return _open_to(row, viewer_id)


def _open_to(row, viewer_id: int | None, moderating: bool = False) -> bool:
    """What `readable` and `archived_readable` both ask, deletion aside. Any failure is a refusal."""
    if hidden_here(row, viewer_id is not None) or \
            (not moderating and switched_off(row, viewer_id)):
        return False
    try:
        if isinstance(row, Post):
            reads_post.refuse_unreadable_post(row, viewer_id, Restrictions(viewer_id), moderating)
        else:
            if not can_view(row, viewer_id):
                return False
            reads_post.refuse_private_thread(db.session.get(Community, row.community_id), viewer_id)
            return readable(row.post, viewer_id, moderating)
    except Exception:
        return False
    return True
