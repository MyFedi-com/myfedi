"""The work waiting for the admin who opens the admin home page: a card for each queue they may work (the reports have a
second, for those escalated), counting what waits within their scope and the picked domain, and linking to the queue.
"""
from __future__ import annotations

from typing import NamedTuple

from flask import url_for
from flask_babel import _
from flask_login import current_user

from app.admin.picker import admin_registration_modes
from app.admin.scope import scope_for
from app.constants import REPORT_STATE_ESCALATED, REPORT_STATE_NEW
from app.local_only import without_local_only_actors
from app.models import Report, User, UserRegistration
from app.permissions import user_access


class Card(NamedTuple):
    """One queue on the admin home page, with how many wait in it."""

    key: str
    label: str
    count: int
    url: str
    link_text: str


def pending_registrations(scope):
    """The applications waiting in `scope`, oldest first, as the approval queue lists them. The onion's accounts are
    approved on the onion.
    """
    registrations = without_local_only_actors(UserRegistration.query.join(User, User.id == UserRegistration.user_id)
                                              .filter(scope.clause(User.site_domain_id)), User)
    return registrations.filter(UserRegistration.status == 0).order_by(UserRegistration.created_at)


def work_cards() -> list[Card]:
    """The cards for the queues the current user may work. Registrations have one only where some domain takes
    applications.
    """
    user_id = current_user.get_id()
    cards = []
    if user_access('administer all users', user_id, anywhere=True):
        reports = Report.query.filter(scope_for('administer all users').report_clause())
        new = reports.filter(Report.status == REPORT_STATE_NEW).count()
        escalated = reports.filter(Report.status == REPORT_STATE_ESCALATED).count()
        cards.append(Card('reports', _('Open reports'), new + escalated, url_for('admin.admin_reports'),
                          _('Open the report queue')))
        cards.append(Card('escalated', _('Escalated to admins'), escalated,
                          url_for('admin.admin_reports', status='escalated'), _('Show escalated reports')))
    if 'RequireApplication' in admin_registration_modes() and \
            user_access('approve registrations', user_id, anywhere=True):
        cards.append(Card('registrations', _('Sign-ups waiting for approval'),
                          pending_registrations(scope_for('approve registrations')).count(),
                          url_for('admin.admin_approve_registrations'), _('Review applications')))
    return cards
