"""Profiles a member has let search engines crawl (the settings page's "Allow my profile in search").

robots.txt disallows `/u/`; a listed profile gets an `Allow: /u/<name>$` line in its domain's robots.txt, for the page
itself and not what is under it, and an entry in the sitemap. On a domain that requires login to browse, a logged-out
reader may open a listed profile page, but not the posts, comments and members it links to.

Only a page search engines can read and index is listed: a local account's, on its home domain and in good standing,
whose owner lets their posts appear in search too and does not ask for signed-in readers only.
"""
from __future__ import annotations

import re

from flask import g
from sqlalchemy import or_

from app.extensions import db
from app.models import User
from app.storefront import current_storefront

_SAFE_NAME = re.compile(r'[A-Za-z0-9_]+')


def _listed_clause():
    """The accounts listed on this storefront, as a condition on User; None where it lists no one."""
    storefront = current_storefront()
    if not storefront.federates:
        return None
    home = User.site_domain_id == storefront.id
    if storefront.is_primary:
        home = or_(home, User.site_domain_id.is_(None))
    return db.and_(home, User.ap_id.is_(None), User.profile_in_search.is_(True), User.indexable.is_(True),
                   User.deleted.isnot(True), User.banned.isnot(True), User.verified.is_(True),
                   User.registration_pending_since.is_(None), User.requires_login.is_(False))


def listed_profile_names() -> list[str]:
    """The user names of this storefront's profiles that robots.txt allows (and, where browsing is open, the sitemap
    lists), in order."""
    clause = _listed_clause()
    if g.get('site') is None or clause is None:
        return []
    names = db.session.execute(db.select(User.user_name).where(clause).order_by(User.user_name)).scalars()
    return [name for name in names if name and _SAFE_NAME.fullmatch(name)]


def listed_here(user) -> bool:
    """Whether `user`'s profile is listed on this storefront: a logged-out reader may open it even where the domain
    requires login to browse."""
    clause = _listed_clause()
    if clause is None or user is None or user.id is None or not _SAFE_NAME.fullmatch(user.user_name or ''):
        return False
    return db.session.execute(db.select(User.id).where(clause, User.id == user.id)).first() is not None
