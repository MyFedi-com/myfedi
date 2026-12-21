"""An admin's deletion of a community, with a grace period (usability D8).

Deleting a community from the admin list was immediate and could not be undone. Now the admin's confirmation hides
the community (banned, as before) and schedules its deletion for GRACE_DAYS later, logged with the admin's reason.
Until then any admin who may administer it can restore it from the Communities list, which puts `banned` back as it
was and logs that too. The daily job (delete_due_communities, in app/admin/routes.py beside the deletion task)
deletes what is due: members on other servers are unsubscribed first and the row goes, as the immediate deletion
did.
"""
from __future__ import annotations

from datetime import timedelta

from app.extensions import db
from app.models import Community, CommunityDeletion, utcnow
from app.utils import add_to_modlog

GRACE_DAYS = 7


def schedule_deletion(community: Community, actor, reason: str) -> CommunityDeletion:
    """Hide `community` and schedule its deletion. A second request while one waits keeps the first's date."""
    pending = db.session.get(CommunityDeletion, community.id)
    if pending is None:
        pending = CommunityDeletion(community_id=community.id, requested_by=actor.id, reason=reason,
                                    was_banned=bool(community.banned), due_at=utcnow() + timedelta(days=GRACE_DAYS))
        db.session.add(pending)
        add_to_modlog('delete_community', actor=actor, reason=reason, community=community,
                      link_text=community.display_name())
    community.banned = True   # hidden from everyone until it is restored or deleted
    db.session.commit()
    return pending


def restore(community: Community, actor) -> bool:
    """Call off `community`'s scheduled deletion. False if none waits."""
    pending = db.session.get(CommunityDeletion, community.id)
    if pending is None:
        return False
    community.banned = pending.was_banned
    db.session.delete(pending)
    add_to_modlog('restore_community', actor=actor, community=community, link_text=community.display_name())
    db.session.commit()
    return True


def deletion_pending(community_id: int) -> CommunityDeletion | None:
    """The deletion `community_id` waits for, if any. While one waits the community stays hidden: only restore()
    unhides it, so no other path may clear `banned` (the admin edit form records the choice in `was_banned`, for
    the restore; the owner's restore is refused)."""
    return db.session.get(CommunityDeletion, community_id)


def pending_deletions(community_ids) -> dict[int, CommunityDeletion]:
    """The scheduled deletions among `community_ids`, by community id."""
    ids = list(community_ids)
    if not ids:
        return {}
    rows = CommunityDeletion.query.filter(CommunityDeletion.community_id.in_(ids)).all()
    return {row.community_id: row for row in rows}
