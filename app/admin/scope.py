"""What an /admin list shows a holder whose grant is on some domains only.

A list route is opened with `@permission_held_anywhere(permission)` and filters its query with `scope_for(permission)`,
so a holder on domain X sees X's rows and nobody sees an unfiltered list they could not act on. The domain picker
narrows the list to one of the holder's domains; the choice is kept in the session, so paging keeps it.
"""
from typing import NamedTuple

from flask import g, session
from flask_login import current_user
from sqlalchemy import and_, or_, select, true

from app.models import Community, Report, User
from app.permissions import REPORT_ON_USER, domain_clause, domains_for, user_access
from app.storefront import current_storefront, domain_rows

SESSION_KEY = 'admin_domain'


class Scope(NamedTuple):
    """The domains one admin list may show the current user. Made by `scope_for`; its clauses go into the list's query.
    """

    domains: frozenset[int] | None   # what the list is filtered to: None for everything
    choices: list[tuple[int, str]]   # every domain the holder may see
    picked: int | None

    def clause(self, column):
        """`column`, a `site_domain_id`, within this scope."""
        return domain_clause(column, self.domains)

    @property
    def unfiltered(self) -> bool:
        """Whether the list shows every row, whatever its domain."""
        return self.domains is None

    @property
    def held(self) -> bool:
        """Whether the permission is held anywhere at all: on the whole instance, or on some domain."""
        return self.domains is None or bool(self.domains)

    def community_clause(self, community_id_column):
        """A row whose `community_id_column` names a community homed within this scope."""
        if self.unfiltered:
            return true()
        return community_id_column.in_(select(Community.id).where(self.clause(Community.site_domain_id)))

    def user_clause(self, user_id_column):
        """A row whose `user_id_column` names an account homed within this scope."""
        if self.unfiltered:
            return true()
        return user_id_column.in_(select(User.id).where(self.clause(User.site_domain_id)))

    def report_clause(self):
        """A report about something within this scope: an account's, by where it is homed; anything else's, by the
        community it is in (app.permissions.home_domain_id)."""
        if self.unfiltered:
            return true()
        return or_(and_(Report.type == REPORT_ON_USER, self.user_clause(Report.suspect_user_id)),
                   and_(Report.type != REPORT_ON_USER, self.community_clause(Report.in_community_id)))


def domain_choices(held: frozenset[int] | None) -> list[tuple[int, str]]:
    """The domains a picker offers: those `held` covers, less any local-only domain other than this storefront, which is
    never named off its own domain, to an admin no more than to anyone else.
    """
    here_id = current_storefront().id
    return [(row.id, row.domain) for row in domain_rows()
            if row.id is not None and (held is None or row.id in held) and (row.federates or row.id == here_id)]


def may_create_account_on(domain, actor=None) -> bool:
    """Whether `actor` (by default the current user) may add an account to `domain`: `administer all users` on it
    decides, whatever the domain's registration setting, which only says whether the public may sign up.
    """
    return user_access('administer all users', actor.id if actor is not None else current_user.get_id(), on=domain)


def creatable_domains(actor=None) -> list:
    """The hosted domains `actor` (by default the current user) may add an account to."""
    return [row for row in domain_rows() if may_create_account_on(row, actor)]


def scope_for(permission: str) -> Scope:
    """The current user's scope for `permission`, narrowed by the picker (app.admin.picker: `?domain=<id>` picks one
    domain and `?domain=0` them all again); a domain the holder may not see is ignored. Kept in `g` for the picker.
    """
    held = domains_for(permission, current_user.get_id())
    choices = domain_choices(held)
    picked = session.get(SESSION_KEY) or None
    if picked not in {domain_id for domain_id, _ in choices}:
        picked = None
    scope = Scope(frozenset({picked}) if picked else held, choices, picked)
    g.admin_scope = scope
    return scope
