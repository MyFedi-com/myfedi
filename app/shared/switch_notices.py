"""The notice to a community's owners when their domain stops showing it, because its NSFW or NSFL switch went off.

Any page that can change a domain's switches calls `switches` before it writes and `tell_owners` after it commits. The
two readings are of what each domain ends up with, so a sister that inherits a switch is covered when the default
domain's changes.
"""
from flask_babel import _, force_locale
from sqlalchemy import or_

import app.domain_config as domain_config
import app.storefront as storefront
from app.constants import NOTIF_MODERATION
from app.extensions import db
from app.models import Community, CommunityMember, Notification, User
from app.utils import get_recipient_language, shorten_string

MARKS = ('nsfw', 'nsfl')


def switches() -> dict[int | None, dict[str, bool]]:
    """Whether each hosted domain, by its row's id, shows each mark now."""
    return {row.id: {mark: bool(domain_config.effective(row)[f'enable_{mark}']) for mark in MARKS}
            for row in storefront.domain_rows()}


def _hides(shown: dict[str, bool], community: Community) -> bool:
    """Whether a domain whose switches are `shown` keeps `community` off it."""
    return any(getattr(community, mark) and not shown[mark] for mark in MARKS)


def tell_owners(before: dict[int | None, dict[str, bool]], actor: User) -> None:
    """Tell the owners of each local community that its own domain showed under `before` (`switches`, read before the
    change) and hides now. Not `actor`, who made the change. Commits."""
    now = switches()
    for row in storefront.domain_rows():
        was, shown = before.get(row.id), now[row.id]
        off = [mark for mark in MARKS if was is not None and was[mark] and not shown[mark]]
        if not off:
            continue
        marked = Community.query.filter(storefront.on_domain(row, Community), Community.ap_id.is_(None),
                                        Community.banned.is_(False),
                                        or_(*(getattr(Community, mark).is_(True) for mark in off)))
        for community in marked.all():
            if not _hides(was, community):
                _tell(community, row.domain, ' / '.join(mark.upper() for mark in off if getattr(community, mark)), actor)
    db.session.commit()


def _tell(community: Community, domain: str, marks: str, actor: User) -> None:
    """Add the notice for each of `community`'s owners, uncommitted."""
    owners = User.query.join(CommunityMember, CommunityMember.user_id == User.id).filter(
        CommunityMember.community_id == community.id, CommunityMember.is_owner.is_(True), User.id != actor.id,
        User.ap_id.is_(None), User.deleted.is_(False))
    for owner in owners.all():
        with force_locale(get_recipient_language(owner.id)):
            title = _('Your community %(community)s is hidden on %(domain)s, which no longer shows %(marks)s content',
                      community=shorten_string(community.title, 40), domain=shorten_string(domain, 40), marks=marks)
        db.session.add(Notification(title=shorten_string(title, 150), url=f'/c/{community.link()}', user_id=owner.id,
                                    author_id=None, notif_type=NOTIF_MODERATION, subtype='community_switched_off',
                                    targets={'gen': '0', 'community_id': community.id}))
        owner.unread_notifications = (owner.unread_notifications or 0) + 1
