"""Bulk actions in the admin queues and lists (usability D19).

A wave of N spam sign-ups took N clicks, each with its own page load. The registration queue, the report queue, the
users list (delete, ban, mark verified) and the communities list (delete, with its grace period) now have a checkbox
per row and an action for the rows ticked. A ban or a community deletion asks for one reason for them all, for the
modlog; a bulk ban purges nothing and bans no IP address, which stay choices made one account at a time. The first POST shows one confirmation
naming how many rows and which; the second, with `confirmed`, acts. Each row goes through the same function and the
same permission test as its own button, so a row `current_user` may not act on, or one no longer waiting, is skipped
and counted rather than failing the rest.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Callable

from flask import abort, flash, redirect, request, url_for
from werkzeug.exceptions import NotFound
from flask_babel import _, ngettext
from flask_login import current_user

from app.extensions import db
from app.admin import bp
from app.admin.community_deletion import GRACE_DAYS, schedule_deletion
from app.admin.routes import REPORT_STATUS_FILTERS, _open_report_in_scope, delete_user_account
from app.shared.registration import approve_registration, deny_registration, pending_application
import app.shared.admin as shared_admin
from app.admin.scope import scope_for
from app.constants import SRC_WEB
from app.models import Community, CommunityDeletion, Report, User, UserRegistration
from app.permissions import may_act_on_user, may_ban, user_access
from app.shared.report import ignore_report, resolve_report
from app.shared.user import ban_user
from app.utils import login_required, permission_held_anywhere, render_template

MAX_ROWS = 500       # more than any page lists; a longer list is refused rather than cut short
SHOWN_NAMES = 50     # the confirmation names this many, then says how many more


def selected_ids() -> list[int]:
    """The ids ticked, in order, each once."""
    ids = []
    for value in request.form.getlist('ids'):
        if value.isascii() and value.isdigit() and int(value) not in ids:
            ids.append(int(value))
    if len(ids) > MAX_ROWS:
        abort(400)
    return ids


def bulk_reason() -> str:
    return (request.form.get('reason') or '').strip()[:400]


def _confirm_or_run(ids: list[int], names: list[str], action: str, question: str, button: str,
                    run: Callable[[int], bool], done: Callable[[int], str], back: str, destructive: bool,
                    reason_label: str | None = None):
    """`reason_label`: the confirmation asks for a reason, required, which `run` reads with bulk_reason()."""
    if not ids:
        flash(_('Nothing was selected.'), 'warning')
        return redirect(back)
    reason_missing = bool(reason_label) and request.form.get('confirmed') == '1' and not bulk_reason()
    if request.form.get('confirmed') != '1' or reason_missing:
        return render_template('admin/bulk_confirm.html', title=question, question=question, ids=ids,
                               names=names[:SHOWN_NAMES], more=max(0, len(names) - SHOWN_NAMES), action=action,
                               back=back, destructive=destructive, form_action=request.path, button=button,
                               reason_label=reason_label, reason=bulk_reason(), reason_missing=reason_missing)
    acted = sum(1 for row_id in ids if run(row_id))
    message = done(acted)
    skipped = len(ids) - acted
    if skipped:
        message += ' ' + ngettext('%(num)d was skipped: it was no longer waiting, or is not yours to act on.',
                                  '%(num)d were skipped: they were no longer waiting, or are not yours to act on.',
                                  skipped)
    flash(message, 'warning' if skipped else 'success')
    return redirect(back)


# ---------------------------------------------------------------------------------------------------------------------
# Registrations

@bp.route('/approve_registrations/bulk', methods=['POST'])
@login_required
@permission_held_anywhere('approve registrations')
def admin_approve_registrations_bulk():
    action = request.form.get('action')
    if action not in ('approve', 'deny'):
        abort(400)
    ids = selected_ids()

    def eligible(user):
        return user is not None and user_access('approve registrations', current_user.get_id(), on=user)

    def run(user_id):
        user = db.session.get(User, user_id)
        if not eligible(user):
            return False
        decide = approve_registration if action == 'approve' else deny_registration
        return decide(user, current_user)

    # only applications still waiting that the actor may decide: no one else's name is shown
    waiting = User.query.join(UserRegistration, UserRegistration.user_id == User.id).filter(
        User.id.in_(ids), UserRegistration.status == 0).all() if ids else []
    users = {user.id: user for user in waiting if eligible(user)}
    names = [users[user_id].user_name for user_id in ids if user_id in users]
    if action == 'approve':
        question = ngettext('Approve %(num)d application?', 'Approve %(num)d applications?', len(ids))
        done = lambda n: ngettext('%(num)d application approved.', '%(num)d applications approved.', n)   # noqa: E731
    else:
        question = ngettext('Deny %(num)d application and delete the account?',
                            'Deny %(num)d applications and delete the accounts?', len(ids))
        done = lambda n: ngettext('%(num)d application denied.', '%(num)d applications denied.', n)   # noqa: E731
    button = ngettext('Approve %(num)d', 'Approve %(num)d', len(ids)) if action == 'approve' else \
        ngettext('Deny and delete %(num)d', 'Deny and delete %(num)d', len(ids))
    return _confirm_or_run(ids, names, action, question, button, run, done,
                           url_for('admin.admin_approve_registrations'), destructive=action == 'deny')


# ---------------------------------------------------------------------------------------------------------------------
# Reports

@bp.route('/reports/bulk', methods=['POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_reports_bulk():
    action = request.form.get('action')
    if action not in ('resolve', 'ignore'):
        abort(400)
    ids = selected_ids()
    scope = scope_for('administer all users')
    reports = Report.query.filter(Report.id.in_(ids), Report.status.in_(REPORT_STATUS_FILTERS['open']),
                                  scope.report_clause()).all() if ids else []
    reasons = {report.id: report.reasons or _('(no reason given)') for report in reports}

    def run(report_id):
        try:
            report = _open_report_in_scope(report_id, scope)
        except NotFound:   # a report another admin has closed, or one outside the scope
            return False
        if action == 'resolve':
            resolve_report(report, also_resolve_others=False, actor=current_user)
        else:
            ignore_report(report, current_user)
        return True

    names = [f'#{report_id}: {reasons[report_id]}' for report_id in ids if report_id in reasons]
    if action == 'resolve':
        question = ngettext('Resolve %(num)d report?', 'Resolve %(num)d reports?', len(ids))
        done = lambda n: ngettext('%(num)d report resolved.', '%(num)d reports resolved.', n)   # noqa: E731
    else:
        question = ngettext('Ignore %(num)d report? New reports about the same things will be ignored too.',
                            'Ignore %(num)d reports? New reports about the same things will be ignored too.',
                            len(ids))
        done = lambda n: ngettext('%(num)d report ignored.', '%(num)d reports ignored.', n)   # noqa: E731
    button = ngettext('Resolve %(num)d', 'Resolve %(num)d', len(ids)) if action == 'resolve' else \
        ngettext('Ignore %(num)d', 'Ignore %(num)d', len(ids))
    return _confirm_or_run(ids, names, action, question, button, run, done, _back('admin.admin_reports'),
                           destructive=action == 'ignore')


# ---------------------------------------------------------------------------------------------------------------------
# Users

@bp.route('/users/bulk', methods=['POST'])
@login_required
@permission_held_anywhere('administer all users')
def admin_users_bulk():
    action = request.form.get('action')
    if action not in USER_ACTIONS:
        abort(400)
    ids = selected_ids()
    fits, act, question, done, button, destructive, reason_label = USER_ACTIONS[action]

    def eligible(user):
        return user is not None and may_act_on_user(current_user, user, 'administer all users') and fits(user)

    def run(user_id):
        user = db.session.get(User, user_id)
        if not eligible(user):
            return False
        act(user)
        return True

    # only accounts the actor may act on this way: no one else's name is shown
    users = {user.id: user for user in User.query.filter(User.id.in_(ids)) if eligible(user)} if ids else {}
    names = [users[user_id].link() for user_id in ids if user_id in users]
    return _confirm_or_run(ids, names, action, question(len(ids)), button(len(ids)), run, done,
                           _back('admin.admin_users'), destructive=destructive,
                           reason_label=reason_label() if reason_label else None)


def _listed(user) -> bool:
    """An account the users list offers a box for, the actor's administering it apart: not user 1, not deleted."""
    return user.id != 1 and not user.deleted


def _may_bulk_ban(user) -> bool:
    return _listed(user) and not user.banned and user.id != current_user.id and not user.is_ban_exempt() and \
        may_ban(current_user, user)


def _ban(user) -> None:
    no = SimpleNamespace(data=False)
    ban_user(SimpleNamespace(person_id=user.id, reason=SimpleNamespace(data=bulk_reason()), purge=no,
                             ip_address=no, flush=no), SRC_WEB, quiet=True)


def _verify(user) -> None:
    shared_admin.set_verified(user, True)   # as the Edit user page does when its box is ticked
    db.session.commit()


USER_ACTIONS = {
    'delete': (_listed, delete_user_account,
               lambda n: ngettext('Delete %(num)d account?', 'Delete %(num)d accounts?', n),
               lambda n: ngettext('%(num)d account hidden and being deleted in the background.',
                                  '%(num)d accounts hidden and being deleted in the background.', n),
               lambda n: ngettext('Delete %(num)d account', 'Delete %(num)d accounts', n), True, None),
    'ban': (_may_bulk_ban, _ban,
            lambda n: ngettext('Ban %(num)d account?', 'Ban %(num)d accounts?', n),
            lambda n: ngettext('%(num)d account banned.', '%(num)d accounts banned.', n),
            lambda n: ngettext('Ban %(num)d account', 'Ban %(num)d accounts', n), True,
            lambda: _('Reason, for the modlog (their posts and comments stay, and no IP address is banned)')),
    'verify': (lambda user: _listed(user) and not user.verified and not pending_application(user), _verify,
               lambda n: ngettext("Mark %(num)d account's email address verified?",
                                  "Mark %(num)d accounts' email addresses verified?", n),
               lambda n: ngettext('%(num)d account marked verified.', '%(num)d accounts marked verified.', n),
               lambda n: ngettext('Mark %(num)d verified', 'Mark %(num)d verified', n), False, None),
}


# ---------------------------------------------------------------------------------------------------------------------
# Communities

@bp.route('/communities/bulk', methods=['POST'])
@login_required
@permission_held_anywhere('administer communities pages')
def admin_communities_bulk():
    """Delete the communities ticked: each hidden now and deleted after the grace period, restorable until then."""
    if request.form.get('action') != 'delete':
        abort(400)
    ids = selected_ids()

    def eligible(community):
        return community is not None and db.session.get(CommunityDeletion, community.id) is None and \
            user_access('administer communities pages', current_user.get_id(), on=community)

    def run(community_id):
        community = db.session.get(Community, community_id)
        if not eligible(community):
            return False
        schedule_deletion(community, current_user, bulk_reason())
        return True

    communities = {c.id: c for c in Community.query.filter(Community.id.in_(ids)) if eligible(c)} if ids else {}
    names = [communities[cid].display_name() for cid in ids if cid in communities]
    question = ngettext('Delete %(num)d community? It is hidden now, and deleted for good after %(days)d days unless '
                        'restored.',
                        'Delete %(num)d communities? They are hidden now, and deleted for good after %(days)d days '
                        'unless restored.', len(ids), days=GRACE_DAYS)
    done = lambda n: ngettext('%(num)d community hidden, and to be deleted in %(days)d days.',   # noqa: E731
                              '%(num)d communities hidden, and to be deleted in %(days)d days.', n, days=GRACE_DAYS)
    button = ngettext('Delete %(num)d community', 'Delete %(num)d communities', len(ids))
    return _confirm_or_run(ids, names, 'delete', question, button, run, done, _back('admin.admin_communities'),
                           destructive=True, reason_label=_('Reason, for the modlog'))


def _back(endpoint: str) -> str:
    """The list page to return to, with the filters it was showing: `back` when it is that page, else the page."""
    page = url_for(endpoint)
    back = request.form.get('back', '')
    return back if back == page or back.startswith(page + '?') else page
