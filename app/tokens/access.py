"""Who may see a token set's owner (modern UI spec §5.3; plan P0 task 6). Every refusal looks the same to the
caller: the stylesheet route answers 404, and a page simply does not link the set.

- a domain's set, only on that domain;
- a community's, only for a local community this request could open (not banned, not hidden here, and for a private
  community only for its members);
- a profile's or a user's, only for a local account that is not deleted, banned or hidden here;
- a custom theme's counterpart, only on the theme's own domain (custom themes CT3; custom theme tokens spec §3.1).
"""
from __future__ import annotations

from flask_login import current_user

from app.extensions import db
import app.models as models
import app.storefront as storefront
import app.utils as utils   # app.utils imports app.ui, which imports this package: looked up when called
from app.local_only import hidden_here
from app.tables import themes


def owner_visible(kind: str, owner_id: int) -> bool:
    """Whether this request may see owner (`kind`, `owner_id`)'s set."""
    if kind == 'domain':
        return owner_id == storefront.current_storefront().instance_id
    if kind == 'community':
        community = db.session.get(models.Community, owner_id)
        if community is None or community.banned or community.ap_id is not None or hidden_here(community):
            return False
        if community.private:
            return current_user.is_authenticated and community.id in utils.community_membership_private(current_user.id)
        return True
    if kind in ('profile', 'user'):
        user = db.session.get(models.User, owner_id)
        return user is not None and user.ap_id is None and not user.deleted and not user.banned and \
            not hidden_here(user)
    if kind == 'theme':
        theme = db.session.get(themes.CustomTheme, owner_id)
        return theme is not None and theme.site_domain_id == storefront.current_storefront().id
    return False
