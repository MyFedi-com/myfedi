"""Profiles a member has let search engines crawl (the settings page's "Allow my profile in search").

robots.txt disallows `/u/` for every crawler: a profile is personal, so it stays out of search unless its owner says
otherwise. A member who ticks the setting gets an `Allow: /u/<name>$` line in this domain's robots.txt, which beats
`Disallow: /u/` as the longer match (RFC 9309). The `$` keeps it to the profile page itself, so `/u/<name>/...` (their
comment list, feeds, followers) stays disallowed, and `/u/<name>2` is not covered. On a domain that needs no login to
browse, the profile is also listed in the sitemap.

On a domain that requires login to browse, a listed profile page is the one thing a logged-out reader may open (its
owner's choice, made public): the page itself, which shows what their privacy settings show anyone. Everything it
links to (posts, comments, feeds, other members) still asks for a login, and the sitemap stays closed there.

A profile is listed only where search engines can read it and index it:
- a local account whose home domain is the storefront asked (a crawler indexes the canonical page, on its home
  domain); never a remote one;
- its owner also lets their posts appear in search (`indexable`): without that, the profile page carries
  `noindex`, and crawling it would find nothing to index;
- not deleted, not banned, verified and not waiting on a paid signup (the page 404s, or the account is not yet in
  use), and not one that asks to be shown to signed-in readers only (`requires_login`);
- on a domain that federates: a local-only domain's accounts are hidden from logged-out readers.

A name outside letters, digits and underscore is left out rather than written into robots.txt, where `*` and `$`
are patterns and a line break would start a new rule. Names are listed in order, so the file is stable.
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
