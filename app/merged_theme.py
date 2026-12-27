"""A merged community page's theme: the context layer of `/c/<name>` when it shows several same-named communities. By
default the representative's (the community heading the page); an admin with an instance-wide "change instance settings"
grant can pick another member's, or none. The choice is kept per domain, as each domain's page can be headed by a
different community (its own local one leads there).

A choice is checked against the members of the page as this reader sees them: one no longer among them (gone, hidden
from this reader, now private) shows the representative's instead, so a page never takes the theme of a community its
reader could not open. Its set's own visibility rules apply after that, as for any context layer.
"""
from __future__ import annotations

from app.extensions import db
from app.tables.themes import MergedViewTheme
import app.storefront as storefront
from app.plain_names import name_key
from app.utils import user_access
from app.models import CommunityBan
from app.utils import banned_instances, communities_banned_from

REPRESENTATIVE = 'representative'
NONE = 'none'
KEEP = 'keep'   # the form's value for a choice another admin made that this one cannot see: left as it is


def _row(name: str):
    """The choice stored for the merged page `name` on this storefront, or None."""
    return db.session.query(MergedViewTheme).filter_by(instance_id=storefront.current_storefront().instance_id,
                                                       name_key=name_key(name)).first()


def theme_owner(community, members) -> int | None:
    """The community whose set is the page's context layer: `community`'s on a page that merges nothing."""
    if len(members or []) < 2:
        return community.id
    representative = members[0]
    row = _row(representative.name)
    if row is None:
        return representative.id
    if row.shows_none:
        return None
    return row.community_id if any(member.id == row.community_id for member in members) else representative.id


def current_choice(members) -> str:
    """The form's value: REPRESENTATIVE, NONE or a member's id as text."""
    row = _row(members[0].name) if members else None
    if row is None:
        return REPRESENTATIVE
    return NONE if row.shows_none else str(row.community_id)


def may_choose(user) -> bool:
    """Whether `user` may set a merged page's theme. The form asks before showing it, and the route must ask again."""
    return bool(user is not None and user.is_authenticated and not user.banned and
                user_access('change instance settings', user.id))


def choose(members, choice: str) -> bool:
    """Store `choice` (REPRESENTATIVE, NONE, or one of `members`' ids as text) for the page `members` make up; False,
    with nothing stored, for anything else. The caller commits."""
    if len(members or []) < 2:
        return False
    if choice == KEEP:
        return True
    if choice not in (REPRESENTATIVE, NONE) and choice not in {str(member.id) for member in members}:
        return False
    row = _row(members[0].name)
    if choice == REPRESENTATIVE:
        if row is not None:
            db.session.delete(row)
        return True
    if row is None:
        row = MergedViewTheme(instance_id=storefront.current_storefront().instance_id,
                              name_key=name_key(members[0].name))
        db.session.add(row)
    row.shows_none = choice == NONE
    row.community_id = None if choice == NONE else int(choice)
    return True


def postable(members, user) -> list:
    """The members of a merged page `user` may post in, the representative first: not banned from it, its instance
    not banned by them, and not restricted to its moderators unless they moderate it (the page's own `may_post`)."""
    if user is None or not user.is_authenticated:
        return []
    refused = set(banned_instances(user.id))
    ids = [member.id for member in members]
    # A fresh query beside the memoized list, so a new ban counts at once
    banned = set(communities_banned_from(user.id)) | {row[0] for row in db.session.query(CommunityBan.community_id)
                                                     .filter(CommunityBan.user_id == user.id,
                                                             CommunityBan.community_id.in_(ids))}
    return [member for member in members
            if member.id not in banned and member.instance_id not in refused and
            (not member.restricted_to_mods or member.is_moderator(user))]
