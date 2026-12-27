"""Which domain an /admin settings page edits.

Each domain is a tenant with a configuration of its own. A settings page edits one tenant: the domain picker in the
admin navigation chooses it, and the choice is the one the list pages' picker keeps (app.admin.scope), so a domain
picked on one page is the domain every page is for. A list's "All" is, on a settings page, the default domain.

A field a sister domain leaves blank is the default domain's: the page shows that value as the field's placeholder, or
names it in the choice to inherit it.
"""
from __future__ import annotations

from typing import Callable, NamedTuple

from flask import g, request, session
from flask_login import current_user

from app.extensions import db
from app.admin.scope import SESSION_KEY, domain_choices
from app.domain_config import effective, own_config
from app.models import DomainConfig, SiteDomain, default_config
from app.permissions import user_access
from app.storefront import DomainInfo, default_domain, domain_rows


class Tenant(NamedTuple):
    """The domain a settings page edits, with the rows it reads and writes and the domains its picker offers. Made by
    `tenant_for`.
    """

    domain: DomainInfo
    choices: list[tuple[int, str]]
    default_id: int

    @property
    def is_default(self) -> bool:
        """Whether this is the default domain, whose values the others inherit."""
        return self.domain.is_default

    @property
    def id(self) -> int:
        """The picker's value for this domain: its row's id, 0 for a default domain no row names yet."""
        return self.domain.id or 0

    def stored(self) -> DomainConfig | None:
        """What this domain has set itself: the default domain's row, or a sister's own row (None when it has set
        nothing)."""
        return default_config() if self.is_default else own_config(self.domain.id)

    def target(self) -> DomainConfig:
        """The row a save writes to, made for a sister that has none yet."""
        return default_config() if self.is_default else db.session.get(SiteDomain, self.domain.id).config()

    def inherited(self) -> dict:
        """What a blank field shows here: the default domain's values; nothing on the default domain itself."""
        return {} if self.is_default else effective(default_domain())


def may_edit_branding(domain) -> bool:
    """Whether the current user may change `domain`'s branding (its profile, look and sidebars): `change instance
    settings`, or on a sister `edit domain branding` there."""
    user_id = current_user.get_id()
    return user_access('change instance settings', user_id) or \
        (not domain.is_default and user_access('edit domain branding', user_id, on=domain))


def tenant_for(may_edit: Callable[[DomainInfo], bool]) -> Tenant | None:
    """The tenant a settings page edits, of the domains `may_edit` allows, or None when the user may edit none.

    A page shown (GET) is for the domain `?domain=<id>` picks, which is kept for the other pages; otherwise for the one
    picked before, else the default domain, else the first the user may edit.

    A save (POST) writes the domain its form names (a hidden `domain` field, else the address it was posted to;
    neither, the default domain), never the session's, which another tab may have changed since. A save for a domain
    the user may not edit is refused (None).

    The picker offers the domains `app.admin.scope.domain_choices` names (a local-only one only on itself), and the
    one picked by its id (the Domains page links to each) beside them.
    """
    rows = [row for row in domain_rows() if may_edit(row)]
    if not rows:
        return None
    if request.method == 'POST':
        named = request.form.get('domain', type=int)
        named = request.args.get('domain', 0, type=int) if named is None else named
        domain = next((row for row in rows if row.id == named), None) if named else \
            next((row for row in rows if row.is_default), None)
        if domain is None:
            return None
    else:
        picked = session.get(SESSION_KEY) or None
        domain = next((row for row in rows if picked is not None and row.id == picked), None) or \
            next((row for row in rows if row.is_default), rows[0])
    offered = {domain_id for domain_id, _domain in domain_choices(None)}
    choices = [(row.id or 0, row.domain) for row in rows if row.id is None or row.id in offered or row == domain]
    tenant = Tenant(domain, choices, default_domain().id or 0)
    g.admin_tenant = tenant
    return tenant
