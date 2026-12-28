"""Mastodon's admin API (`/api/v1/admin/*`, `/api/v2/admin/accounts`), mapped onto what PieFed's admin pages do.

A token reaches it only with Mastodon's admin scopes, and no further than the permissions the person holds through the
role they map to (app.oauth_server.admin_scopes). Each route then asks its web page's permission on the row acted on,
and writes through that page's code. Accounts are the admin users page's ('administer all users'); a suspension is
PieFed's ban ('ban users' or 'manage users'), an approval or rejection the registrations page's ('approve
registrations'), a deletion the users page's (never the first account). Reports are the admin reports queue's
('administer all users'), domain blocks and allows the federation page's ('change instance settings'), and IP and e-mail
blocks the sign-up blocks page's ('manage blocklists').

`disable`, `silence` and `sensitive`, their reverses, and warnings are app.shared.account_state's. What PieFed has no
form of is refused (422). Ids pass the gate in front of every id argument (app/hidden_routes.py); a list leaves out what
is hidden on this domain."""
import hashlib
import ipaddress
from datetime import datetime

from flask import g, jsonify, request
from sqlalchemy import false, func, or_, select

from app.extensions import db
from app.admin.routes import delete_user_account
from app.constants import REPORT_STATE_DISCARDED, REPORT_STATE_RESOLVED, SRC_API
from app.local_names import hidden_note_text
from app.local_only import found_here
from app.mastodon import bp, keyed, paging
from app.mastodon.entities import absolute, account, timestamp
from app.mastodon.errors import failure
from app.mastodon.reports import CATEGORIES
from app.mastodon.statuses import Page
from app.mastodon.readable import readable
from app.models import AllowedInstances, BannedInstances, IpBan, Post, PostReply, Report, Role, RoleGrant, User, \
    UserRegistration, unexpired_grant
from app.tables.email_blocks import CanonicalEmailBlock, EmailDomainBlock
from app.oauth_server.admin_scopes import admin_permissions
from app.oauth_server.protect import require_oauth
from app.permissions import ban_refusal, unban_refusal, user_access
from app.shared import account_state, sign_up_blocks
from app.shared import admin as shared_admin
from app.shared import user as shared_user
from app.shared.registration import approve_registration, deny_registration
from app.shared.report import admin_refusal as report_admin_refusal, assign_report, reopen_report, resolve_report
from app.storefront import domain_for_host
from app.utils import Authorised, ip_address

DEFAULT_LIMIT, MAX_LIMIT = 100, 200  # Mastodon's own for its admin lists
_PG_INT_MAX = 2 ** 31 - 1
EPOCH = datetime(1970, 1, 1)
REPORT_ON_COMMUNITY = 3  # a report of a community, which no Mastodon report can name
_CLOSED = (REPORT_STATE_RESOLVED, REPORT_STATE_DISCARDED)
STATE_CHANGES = {'disable': (account_state.set_login_disabled, True),
                 'silence': (account_state.set_silenced, True),
                 'sensitive': (account_state.set_sensitized, True),
                 'enable': (account_state.set_login_disabled, False),
                 'unsilence': (account_state.set_silenced, False),
                 'unsensitive': (account_state.set_sensitized, False)}


def _refused(reason: str, status: int = 422):
    """An error answer in Mastodon's shape."""
    return jsonify({'error': reason}), status


def _not_found():
    """The 404 answer; also given for a row the person may not act on, so its existence is not told."""
    return _refused('Record not found', 404)


def _forbidden():
    """The 403 answer, for a permission the token or the person lacks."""
    return _refused('This action is not allowed', 403)


def _may(permission: str, writing: bool) -> bool:
    """Whether the token may use `permission` at all: the admin scopes' role grants it and the person holds it."""
    return permission in admin_permissions(g.oauth_token.scope, g.oauth_user, writing)


def _fields() -> dict:
    """The request's fields: a JSON body, a form, or the query string, merged as Mastodon reads them."""
    fields = {**request.args.to_dict(), **request.form.to_dict()}
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        fields.update(body)
    return fields


def _truthy(value) -> bool:
    """Whether a field's value means yes, as Mastodon's forms write it."""
    return str(value).lower() in ('true', '1', 'on')


def _id(raw) -> int | None:
    """An id given as text or a number, or None for one that is no id a column could hold."""
    raw = str(raw if raw is not None else '')
    return int(raw) if raw.isdigit() and int(raw) <= _PG_INT_MAX else None


def _paged(query, column, entity):
    """A page of `query` by `column` (an id), cut at `max_id`, `since_id` and `min_id`, which are positions, and sized
    by `limit`; answered with Mastodon's Link header. A row `entity` answers None for is left out of the page."""
    limit = keyed.limit_of(request.args, DEFAULT_LIMIT, MAX_LIMIT)
    max_id, since_id, min_id = (_id(request.args.get(name)) for name in ('max_id', 'since_id', 'min_id'))
    if max_id is not None:
        query = query.filter(column < max_id)
    if since_id is not None:
        query = query.filter(column > since_id)
    if min_id is not None:
        rows = query.filter(column > min_id).order_by(column.asc()).limit(limit).all()[::-1]
    else:
        rows = query.order_by(column.desc()).limit(limit).all()
    response = jsonify([shown for shown in (entity(row) for row in rows) if shown is not None])
    if rows:
        response.headers['Link'] = paging.links(str(rows[0].id), str(rows[-1].id))
    return response


def _role(person: User) -> dict:
    """Mastodon's Role: the person's first unexpired role, or Mastodon's everyone role. Only an admin's carries
    Mastodon's administrator bit, as no other PieFed role maps onto Mastodon's permission bits."""
    role = Role.query.join(RoleGrant, RoleGrant.role_id == Role.id).filter(
        RoleGrant.user_id == person.id, unexpired_grant(RoleGrant.__table__)).order_by(Role.id).first()
    if role is None:
        return {'id': '-99', 'name': '', 'color': '', 'permissions': '0', 'highlighted': False}
    return {'id': str(role.id), 'name': role.name, 'color': '', 'permissions': '1' if role.built_in else '0',
            'highlighted': True}


def admin_account(person: User) -> dict:
    """Mastodon's Admin::Account, with personal data only as the web's admin pages show it to the actor for this
    person, on the person's home domain. The e-mail address and the application's answer need 'administer all users',
    the address they signed in from 'view user details'; otherwise they are '' and null.
    """
    actor = g.oauth_user
    application = UserRegistration.query.filter_by(user_id=person.id).order_by(UserRegistration.id.desc()).first()
    held = admin_permissions(g.oauth_token.scope, actor, False)
    administers = shared_admin.shows_email(actor, person, held)
    shows_ip = shared_admin.shows_address(actor, person, held)
    return {
        'id': str(person.id), 'username': person.user_name,
        'domain': None if person.is_local() else person.ap_domain, 'created_at': timestamp(person.created),
        'email': (person.email or '') if administers else '', 'ip': person.ip_address if shows_ip else None,
        'ips': [{'ip': person.ip_address, 'used_at': timestamp(person.last_seen or person.created)}] if shows_ip
        else [],
        'locale': person.interface_language or '',
        'invite_request': application.answer if application and administers else None,
        'role': _role(person), 'confirmed': bool(person.verified),
        'approved': application is None or application.status != 0, 'disabled': bool(person.login_disabled),
        'silenced': account_state.is_silenced(person), 'suspended': bool(person.banned),
        'sensitized': bool(person.sensitized), 'created_by_application_id': None,
        'invited_by_account_id': None, 'account': account(person, actor.id),
    }


def nobody() -> dict:
    """An Admin::Account naming nobody, for a report whose reporter is hidden here or gone: every field Mastodon's
    schema requires, none of them anyone's, the display name the web's note."""
    epoch = timestamp(EPOCH)
    entity = {'id': '0', 'username': '', 'acct': '', 'display_name': hidden_note_text(), 'locked': False,
              'bot': False, 'discoverable': False, 'indexable': False, 'group': False, 'created_at': epoch, 'note': '',
              'url': '', 'uri': '', 'avatar': absolute(None), 'avatar_static': absolute(None),
              'header': absolute(None), 'header_static': absolute(None), 'followers_count': 0, 'following_count': 0,
              'statuses_count': 0, 'last_status_at': None, 'noindex': True, 'emojis': [], 'hide_collections': True,
              'roles': [], 'fields': []}
    return {'id': '0', 'username': '', 'domain': None, 'created_at': epoch, 'email': '', 'ip': None, 'ips': [],
            'locale': '', 'invite_request': None,
            'role': {'id': '-99', 'name': '', 'color': '', 'permissions': '0', 'highlighted': False},
            'confirmed': False, 'approved': True, 'disabled': False, 'silenced': False, 'suspended': False,
            'sensitized': False, 'created_by_application_id': None, 'invited_by_account_id': None,
            'account': entity}


def _category(report: Report) -> str:
    """Mastodon's category of a report, from the words it was filed with; `other` when they are not Mastodon's."""
    return next((key for key, words in CATEGORIES.items() if words == report.reasons), 'other')


def _suspect(report: Report) -> tuple[User | None, list]:
    """The account a report is about, and the post or comment it names, if any."""
    row = None
    if report.suspect_post_reply_id:
        row = db.session.get(PostReply, report.suspect_post_reply_id)
    elif report.suspect_post_id:
        row = db.session.get(Post, report.suspect_post_id)
    person = row.author if row is not None else \
        (db.session.get(User, report.suspect_user_id) if report.suspect_user_id else None)
    return person, [row] if row is not None else []


def _assignee(report: Report) -> dict | None:
    """The admin who took `report` on, as the queue names them; none when nobody has, or they are gone or hidden here."""
    if report.assigned_account_id is None:
        return None
    person = found_here(User, report.assigned_account_id)
    return admin_account(person) if person is not None and not person.deleted else None


def admin_report(report: Report) -> dict | None:
    """Mastodon's Admin::Report, or None for one with no account to name (its suspect gone). A reporter hidden here,
    or none, is `nobody()`, as alpha's report views name a neutral person."""
    target, rows = _suspect(report)
    if target is None:
        return None
    reporter = shared_admin.shown_reporter(report)
    readable_rows = [row for row in rows if readable(row, g.oauth_user.id, moderating=True)]
    closed = report.status in _CLOSED
    return {
        'id': str(report.id), 'action_taken': closed,
        'action_taken_at': timestamp(report.updated or report.created_at) if closed else None,
        'category': _category(report), 'comment': report.description or '', 'forwarded': False,
        'created_at': timestamp(report.created_at), 'updated_at': timestamp(report.updated or report.created_at),
        'account': admin_account(reporter) if reporter is not None else nobody(),
        'target_account': admin_account(target), 'assigned_account': _assignee(report),
        'action_taken_by_account': None,
        'statuses': Page(g.oauth_user, readable_rows).statuses(readable_rows) if readable_rows else [], 'rules': [],
    }


def _digest(domain: str) -> str:
    """The SHA-256 of a blocked domain, which Mastodon's entity requires."""
    return hashlib.sha256(domain.encode()).hexdigest()


def domain_block(row) -> dict:
    """Mastodon's Admin::DomainBlock for a block on the federation page: a suspension, PieFed's only kind, with the
    reason the page keeps as its public comment."""
    return {'id': str(row.id), 'domain': row.domain, 'digest': _digest(row.domain),
            'created_at': timestamp(row.created_at), 'severity': 'suspend', 'reject_media': True,
            'reject_reports': True, 'private_comment': None, 'public_comment': row.reason, 'obfuscate': False}


def domain_allow(row) -> dict:
    """Mastodon's Admin::DomainAllow, for an entry of the federation page's allowlist."""
    return {'id': str(row.id), 'domain': row.domain, 'created_at': timestamp(row.created_at)}


def _accounts_listed(origin: str | None, status: str | None, staff: bool):
    """The accounts the admin users page lists the person, by Mastodon's filters; None when they administer none."""
    people = shared_admin.accounts(g.oauth_user)
    if people is None:
        return None
    if origin == 'local':
        people = people.filter(User.ap_id.is_(None))
    elif origin == 'remote':
        people = people.filter(User.ap_id.isnot(None))
    pending = select(UserRegistration.user_id).where(UserRegistration.status == 0)
    if status == 'active':
        people = people.filter(User.banned.is_(False), User.id.not_in(pending))
    elif status == 'pending':
        people = people.filter(User.id.in_(pending))
    elif status == 'suspended':
        people = people.filter(User.banned.is_(True))
    elif status == 'disabled':
        people = people.filter(User.login_disabled.is_(True))
    elif status == 'silenced':
        people = people.filter(User.ban_posts.is_(True), User.ban_comments.is_(True))
    elif status == 'sensitized':
        people = people.filter(User.sensitized.is_(True))
    if staff:
        people = people.filter(or_(User.id == 1, User.id.in_(
            select(RoleGrant.user_id).where(unexpired_grant(RoleGrant.__table__)))))
    args = request.args
    for name, column in (('username', User.user_name), ('display_name', User.title), ('email', User.email)):
        if args.get(name):
            people = people.filter(column.ilike(f'%{args[name]}%'))
    if args.get('by_domain'):
        people = people.filter(func.lower(User.ap_domain) == args['by_domain'].strip().lower())
    if args.get('ip'):
        # An address must not be searched for among accounts whose details the person may not see
        details = shared_admin.scope_of('view user details', g.oauth_user)
        if not _may('view user details', False) or details is None:
            return people.filter(false())
        people = people.filter(User.ip_address == args['ip'].strip(), details.clause(User.site_domain_id))
    return people


def _list_accounts(origin, status, staff):
    """A page of the accounts, or a refusal, for both versions of the route."""
    if not _may('administer all users', False):
        return _forbidden()
    people = _accounts_listed(origin, status, staff)
    if people is None:
        return _forbidden()
    return _paged(people, User.id, admin_account)


@bp.route('/api/v1/admin/accounts')
@require_oauth('admin:read:accounts')
def admin_accounts_v1():
    """The accounts, by v1's filters, each a flag of its own."""
    args = request.args
    origin = 'local' if _truthy(args.get('local')) else 'remote' if _truthy(args.get('remote')) else None
    status = next((name for name in ('active', 'pending', 'disabled', 'silenced', 'suspended', 'sensitized')
                   if _truthy(args.get(name))), None)
    return _list_accounts(origin, status, _truthy(args.get('staff')))


@bp.route('/api/v2/admin/accounts')
@require_oauth('admin:read:accounts')
def admin_accounts_v2():
    """The accounts, by v2's filters."""
    args = request.args
    origin = args.get('origin') if args.get('origin') in ('local', 'remote') else None
    status = args.get('status') if args.get('status') in ('active', 'pending', 'disabled', 'silenced', 'suspended') \
        else None
    return _list_accounts(origin, status, args.get('permissions') == 'staff')


def _administered(account_id: int, permission: str = 'administer all users', writing: bool = False):
    """The account `account_id` names, if the token may use `permission` and the person administers it on the web
    (a row they may not act on is answered as none, as the users page does not list it); else a refusal."""
    if not _may(permission, writing):
        return None, _forbidden()
    person = found_here(User, account_id)
    if person is None or person.deleted or shared_admin.accounts(g.oauth_user) is None or \
            not user_access('administer all users', g.oauth_user.id, on=person):
        return None, _not_found()
    return person, None


@bp.route('/api/v1/admin/accounts/<int:account_id>')
@require_oauth('admin:read:accounts')
def admin_account_one(account_id):
    """One account."""
    person, refusal = _administered(account_id)
    return refusal or jsonify(admin_account(person))


def _resolve_named_report(fields: dict) -> None:
    """The report an action names (`report_id`) resolved, as the queue's resolve does, when the person may see it."""
    report_id = _id(fields.get('report_id'))
    report = shared_admin.report_of(g.oauth_user, report_id, 'open') if report_id is not None else None
    if report is not None and report_admin_refusal(g.oauth_user, report) is None:
        resolve_report(report, also_resolve_others=False, actor=g.oauth_user, note=str(fields.get('text') or ''))


@bp.route('/api/v1/admin/accounts/<int:account_id>/action', methods=['POST'])
@require_oauth('admin:write:accounts')
def admin_account_action(account_id):
    """Mastodon's moderation actions. `suspend` is PieFed's ban, by the profile's ban page's rule; `disable`,
    `silence` and `sensitive` are app.shared.account_state's, by the users page's rule; `none` with a text is a
    warning. Each action taken is recorded as a warning (Mastodon's strike) and closes the report it names."""
    fields = _fields()
    kind = fields.get('type', 'none')
    if kind not in account_state.ACTIONS:
        return _refused('Validation failed: type is not one Mastodon knows')
    writing_permission = 'ban users' if kind == 'suspend' else 'administer all users'
    person, refusal = _administered(account_id, writing_permission, writing=True)
    if refusal:
        return refusal
    text = str(fields.get('text') or '')
    report_id = _id(fields.get('report_id'))
    report = shared_admin.report_of(g.oauth_user, report_id, 'open') if report_id is not None else None
    try:
        if kind == 'suspend':
            why = ban_refusal(g.oauth_user, person)
            if why == 'forbidden':
                return _forbidden()
            if why is not None:
                return _refused(f'Validation failed: {why}')
            shared_user.ban_user({'person_id': person.id, 'ban_ip_address': False, 'purge_content': False,
                                  'reason': text}, SRC_API, Authorised(g.oauth_user))
        elif kind != 'none':
            if not shared_admin.may_administer(g.oauth_user, person):
                return _forbidden()
            change, on = STATE_CHANGES[kind]
            change(g.oauth_user, person, on)
        if kind != 'none' or text:
            if kind == 'none' and not shared_admin.may_administer(g.oauth_user, person):
                return _forbidden()
            account_state.warn(g.oauth_user, person, kind, text, report.id if report is not None else None)
        _resolve_named_report(fields)
    except account_state.StateRefused as why:
        return _refused(f'Validation failed: {why}')
    except Exception as error:
        return failure(error)
    return jsonify({})


@bp.route('/api/v1/admin/accounts/<int:account_id>/<any(enable, unsilence, unsensitive):change>', methods=['POST'])
@require_oauth('admin:write:accounts')
def admin_account_lift(account_id, change):
    """Lifting a disable, a silence or a sensitive mark (app.shared.account_state), by the users page's rule."""
    person, refusal = _administered(account_id, writing=True)
    if refusal:
        return refusal
    if not shared_admin.may_administer(g.oauth_user, person):
        return _forbidden()
    change_state, on = STATE_CHANGES[change]
    try:
        change_state(g.oauth_user, person, on)
    except account_state.StateRefused as why:
        return _refused(f'Validation failed: {why}')
    return jsonify(admin_account(person))


@bp.route('/api/v1/admin/accounts/<int:account_id>/unsuspend', methods=['POST'])
@require_oauth('admin:write:accounts')
def admin_account_unsuspend(account_id):
    """The profile's unban, by its rule ('ban users')."""
    person, refusal = _administered(account_id, 'ban users', writing=True)
    if refusal:
        return refusal
    if not person.banned:
        return _refused('Validation failed: the account is not suspended')
    why = unban_refusal(g.oauth_user, person)
    if why is not None:
        return _forbidden() if why == 'forbidden' else _refused(f'Validation failed: {why}')
    shared_user.unban_user({'person_id': person.id}, SRC_API, Authorised(g.oauth_user))
    return jsonify(admin_account(person))


def _application_decided(account_id: int, approve: bool):
    """Approves or rejects an account's registration application, for someone who may decide it."""
    if not _may('approve registrations', True):
        return _forbidden()
    person = found_here(User, account_id)
    if person is None or person.deleted or not shared_admin.may_decide_application(g.oauth_user, person):
        return _not_found()
    entity = admin_account(person)
    decided = (approve_registration if approve else deny_registration)(person, g.oauth_user)
    if not decided:
        return _refused('Validation failed: the account is not pending', 403)
    return jsonify(admin_account(person) if approve else {**entity, 'approved': False})


@bp.route('/api/v1/admin/accounts/<int:account_id>/approve', methods=['POST'])
@require_oauth('admin:write:accounts')
def admin_account_approve(account_id):
    """Approves a pending account."""
    return _application_decided(account_id, True)


@bp.route('/api/v1/admin/accounts/<int:account_id>/reject', methods=['POST'])
@require_oauth('admin:write:accounts')
def admin_account_reject(account_id):
    """Rejects a pending account, which deletes it."""
    return _application_decided(account_id, False)


@bp.route('/api/v1/admin/accounts/<int:account_id>', methods=['DELETE'])
@require_oauth('admin:write:accounts')
def admin_account_delete(account_id):
    """The admin users page's delete, which Mastodon allows only of a suspended account; never the first account."""
    person, refusal = _administered(account_id, writing=True)
    if refusal:
        return refusal
    if not shared_admin.may_delete_account(g.oauth_user, person):
        return _forbidden()
    if not person.banned:
        return _refused('Validation failed: suspend the account first', 403)
    entity = admin_account(person)
    delete_user_account(person, g.oauth_user)
    return jsonify(entity)


@bp.route('/api/v1/admin/reports')
@require_oauth('admin:read:reports')
def admin_reports():
    """The admin reports queue: open ones, or with `resolved` the closed (resolved or ignored); a community's report,
    which names no account, is not listed. A filter naming nobody and one naming an account hidden here list nothing
    alike, so neither is told apart."""
    if not _may('administer all users', False):
        return _forbidden()
    query = shared_admin.reports(g.oauth_user, 'closed' if _truthy(request.args.get('resolved')) else 'open')
    if query is None:
        return _forbidden()
    query = query.filter(Report.type != REPORT_ON_COMMUNITY)
    if request.args.get('account_id'):
        reporter = shared_admin.account_named(request.args['account_id'])
        query = query.filter(Report.reporter_id == reporter.id) if reporter is not None else query.filter(false())
    if request.args.get('target_account_id'):
        target = shared_admin.account_named(request.args['target_account_id'])
        query = query.filter(shared_admin.about_account(target.id if target is not None else 0))
    return _paged(query, Report.id, admin_report)


def _report(report_id: int, status: str | None = None):
    """The report `report_id` names, as the queue shows it to the person (with the account it is about and the one that
    filed it), or a refusal. Give `status` when about to change it: that asks for the write permission, and refuses a
    report about oneself or about someone above."""
    if not _may('administer all users', status is not None):
        return None, _forbidden()
    report = shared_admin.report_of(g.oauth_user, report_id, status)
    if report is None or report.type == REPORT_ON_COMMUNITY or admin_report(report) is None:
        return None, _not_found()
    if status is not None and report_admin_refusal(g.oauth_user, report) is not None:
        return None, _forbidden()
    return report, None


@bp.route('/api/v1/admin/reports/<int:report_id>')
@require_oauth('admin:read:reports')
def admin_report_one(report_id):
    """One report."""
    report, refusal = _report(report_id)
    return refusal or jsonify(admin_report(report))


@bp.route('/api/v1/admin/reports/<int:report_id>/resolve', methods=['POST'])
@require_oauth('admin:write:reports')
def admin_report_resolve(report_id):
    """The queue's resolve (app.shared.report.resolve_report), of an open report."""
    report, refusal = _report(report_id, 'open')
    if refusal:
        return refusal
    resolve_report(report, also_resolve_others=False, actor=g.oauth_user)
    return jsonify(admin_report(report))


@bp.route('/api/v1/admin/reports/<int:report_id>/<any(reopen, assign_to_self, unassign):change>', methods=['POST'])
@require_oauth('admin:write:reports')
def admin_report_change(report_id, change):
    """The queue's reopen (of a closed report) and its assignment to the person asking, or to nobody
    (app.shared.report)."""
    report, refusal = _report(report_id, 'closed' if change == 'reopen' else 'any')
    if refusal:
        return _refused('Validation failed: the report is open') if change == 'reopen' and \
            _report(report_id, 'any')[0] is not None else refusal
    if change == 'reopen':
        reopen_report(report, g.oauth_user)
    else:
        assign_report(report, g.oauth_user, g.oauth_user if change == 'assign_to_self' else None)
    return jsonify(admin_report(report))


def _may_federate(writing: bool) -> bool:
    """Whether the token and the person may see, or with `writing` change, the federation page's lists."""
    return _may('change instance settings', writing) and shared_admin.may_change_federation(g.oauth_user)


@bp.route('/api/v1/admin/domain_blocks')
@require_oauth('admin:read:domain_blocks')
def admin_domain_blocks():
    """The blocked domains."""
    if not _may_federate(False):
        return _forbidden()
    return _paged(shared_admin.instance_blocks(), BannedInstances.id, domain_block)


def _block(block_id: int, writing: bool):
    """The block `block_id` names, or a refusal."""
    if not _may_federate(writing):
        return None, _forbidden()
    row = shared_admin.instance_blocks().filter(BannedInstances.id == block_id).first()
    return row, (None if row is not None else _not_found())


@bp.route('/api/v1/admin/domain_blocks/<int:block_id>')
@require_oauth('admin:read:domain_blocks')
def admin_domain_block(block_id):
    """One blocked domain."""
    row, refusal = _block(block_id, False)
    return refusal or jsonify(domain_block(row))


def _block_refusal(fields: dict) -> str | None:
    """What the federation page's block cannot be: anything but a suspension, a hidden domain, or a private comment
    (the page keeps one reason, shown with the block)."""
    if fields.get('severity', 'suspend') != 'suspend':
        return 'Validation failed: PieFed blocks a domain outright: severity must be suspend'
    if _truthy(fields.get('obfuscate')):
        return 'Validation failed: PieFed does not obfuscate a blocked domain'
    if str(fields.get('private_comment') or '').strip():
        return 'Validation failed: PieFed keeps one comment for a block, the public one'
    for flag in ('reject_media', 'reject_reports'):
        if flag in fields and not _truthy(fields[flag]):
            return f'Validation failed: a suspension rejects everything, so {flag} cannot be false'
    return None


@bp.route('/api/v1/admin/domain_blocks', methods=['POST'])
@require_oauth('admin:write:domain_blocks')
def admin_domain_block_create():
    """A block added to the federation page's blocklist, as its save adds one (its modlog entry and its cache)."""
    if not _may_federate(True):
        return _forbidden()
    fields = _fields()
    domain = shared_admin.normalised_domain(fields.get('domain'))
    if domain is None:
        return _refused("Validation failed: Domain can't be blank")
    if domain_for_host(domain) is not None:
        return _refused('Validation failed: a domain of this site cannot be blocked')
    refusal = _block_refusal(fields)
    if refusal:
        return _refused(refusal)
    if shared_admin.instance_blocks().filter(BannedInstances.domain == domain).first() is not None:
        return _refused('Validation failed: Domain has already been taken')
    shared_admin.block_instance(g.oauth_user, domain, str(fields.get('public_comment') or ''))
    return jsonify(domain_block(shared_admin.instance_blocks().filter(BannedInstances.domain == domain).one()))


@bp.route('/api/v1/admin/domain_blocks/<int:block_id>', methods=['PUT'])
@require_oauth('admin:write:domain_blocks')
def admin_domain_block_update(block_id):
    """A block's public comment changed, as the federation page changes a block's reason."""
    row, refusal = _block(block_id, True)
    if refusal:
        return refusal
    fields = _fields()
    refused = _block_refusal(fields)
    if refused:
        return _refused(refused)
    if 'public_comment' in fields:
        shared_admin.block_instance(g.oauth_user, row.domain, str(fields.get('public_comment') or ''))
    return jsonify(domain_block(shared_admin.instance_blocks().filter(BannedInstances.domain == row.domain).one()))


@bp.route('/api/v1/admin/domain_blocks/<int:block_id>', methods=['DELETE'])
@require_oauth('admin:write:domain_blocks')
def admin_domain_block_delete(block_id):
    """Takes a domain off the blocklist."""
    row, refusal = _block(block_id, True)
    if refusal:
        return refusal
    shared_admin.unblock_instance(g.oauth_user, row.domain)
    return jsonify({})


@bp.route('/api/v1/admin/domain_allows')
@require_oauth('admin:read:domain_allows')
def admin_domain_allows():
    """The federation page's allowlist, which decides only in its allowlist mode, as on the page."""
    if not _may_federate(False):
        return _forbidden()
    return _paged(shared_admin.instance_allows(), AllowedInstances.id, domain_allow)


def _allow(allow_id: int, writing: bool):
    """The allowlist entry `allow_id` names, or a refusal."""
    if not _may_federate(writing):
        return None, _forbidden()
    row = shared_admin.instance_allows().filter(AllowedInstances.id == allow_id).first()
    return row, (None if row is not None else _not_found())


@bp.route('/api/v1/admin/domain_allows/<int:allow_id>')
@require_oauth('admin:read:domain_allows')
def admin_domain_allow(allow_id):
    """One allowed domain."""
    row, refusal = _allow(allow_id, False)
    return refusal or jsonify(domain_allow(row))


@bp.route('/api/v1/admin/domain_allows', methods=['POST'])
@require_oauth('admin:write:domain_allows')
def admin_domain_allow_create():
    """A domain added to the allowlist; one listed already is answered as it is, as Mastodon answers it."""
    if not _may_federate(True):
        return _forbidden()
    domain = shared_admin.normalised_domain(_fields().get('domain'))
    if domain is None:
        return _refused("Validation failed: Domain can't be blank")
    if shared_admin.instance_allows().filter(AllowedInstances.domain == domain).first() is None:
        shared_admin.allow_instance(g.oauth_user, domain)
    return jsonify(domain_allow(shared_admin.instance_allows().filter(AllowedInstances.domain == domain).one()))


@bp.route('/api/v1/admin/domain_allows/<int:allow_id>', methods=['DELETE'])
@require_oauth('admin:write:domain_allows')
def admin_domain_allow_delete(allow_id):
    """Takes a domain off the allowlist."""
    row, refusal = _allow(allow_id, True)
    if refusal:
        return refusal
    shared_admin.disallow_instance(g.oauth_user, row.domain)
    return jsonify({})


BLOCK_MODELS = {'ip_blocks': IpBan, 'email_domain_blocks': EmailDomainBlock,
                'canonical_email_blocks': CanonicalEmailBlock}


def _may_block(writing: bool) -> bool:
    """Whether the token and the person may see, or with `writing` change, the sign-up blocks page's lists."""
    return _may(sign_up_blocks.PERMISSION, writing) and sign_up_blocks.may_manage(g.oauth_user)


def ip_block(row: IpBan) -> dict:
    """Mastodon's Admin::IpBlock. An IP ban blocks one address from everything: `no_access`, with no expiry."""
    ip = ipaddress.ip_address(row.ip_address) if sign_up_blocks.normalised_ip(row.ip_address) else None
    return {'id': str(row.id), 'ip': f'{row.ip_address}/{ip.max_prefixlen}' if ip else row.ip_address or '',
            'severity': 'no_access', 'comment': row.notes or '', 'created_at': timestamp(row.created_at or EPOCH),
            'expires_at': None}


def email_domain_block(row: EmailDomainBlock) -> dict:
    """Mastodon's Admin::EmailDomainBlock. No sign-up attempts are counted, so its history is empty."""
    return {'id': str(row.id), 'domain': row.domain, 'created_at': timestamp(row.created_at), 'history': []}


def canonical_email_block(row: CanonicalEmailBlock) -> dict:
    """Mastodon's Admin::CanonicalEmailBlock: the hash alone, as the address itself is not kept."""
    return {'id': str(row.id), 'canonical_email_hash': row.canonical_email_hash}


ENTITIES = {'ip_blocks': ip_block, 'email_domain_blocks': email_domain_block,
            'canonical_email_blocks': canonical_email_block}


@bp.route('/api/v1/admin/<any(ip_blocks, email_domain_blocks, canonical_email_blocks):kind>')
@require_oauth('admin:read')
def admin_blocks(kind):
    """One of the sign-up blocks page's lists."""
    if not _may_block(False):
        return _forbidden()
    model = BLOCK_MODELS[kind]
    return _paged(model.query, model.id, ENTITIES[kind])


@bp.route('/api/v1/admin/<any(ip_blocks, email_domain_blocks, canonical_email_blocks):kind>/<int:block_id>')
@require_oauth('admin:read')
def admin_block(kind, block_id):
    """One entry of a list."""
    if not _may_block(False):
        return _forbidden()
    row = db.session.get(BLOCK_MODELS[kind], block_id)
    return jsonify(ENTITIES[kind](row)) if row is not None else _not_found()


@bp.route('/api/v1/admin/canonical_email_blocks/test', methods=['POST'])
@require_oauth('admin:read')
def admin_canonical_email_test():
    """The address blocks `email` matches."""
    if not _may_block(False):
        return _forbidden()
    return jsonify([canonical_email_block(row)
                    for row in sign_up_blocks.email_blocks_matching(_fields().get('email'))])


@bp.route('/api/v1/admin/<any(ip_blocks, email_domain_blocks, canonical_email_blocks):kind>', methods=['POST'])
@require_oauth('admin:write')
def admin_block_create(kind):
    """A new block. An IP block is one address, blocked from everything (`no_access`, no expiry); an e-mail domain
    block refuses sign-ups outright (none waits for approval)."""
    if not _may_block(True):
        return _forbidden()
    fields = _fields()
    try:
        if kind == 'ip_blocks':
            if fields.get('severity', 'no_access') != 'no_access':
                return _refused('Validation failed: PieFed blocks an address from everything (no_access)')
            if fields.get('expires_in') not in (None, ''):
                return _refused('Validation failed: PieFed keeps an IP block until it is removed')
            row = sign_up_blocks.add_ip_block(g.oauth_user, fields.get('ip'), str(fields.get('comment') or ''),
                                              own_ip=ip_address())
        elif kind == 'email_domain_blocks':
            if _truthy(fields.get('allow_with_approval')):
                return _refused('Validation failed: PieFed refuses a blocked domain outright')
            row = sign_up_blocks.add_email_domain_block(g.oauth_user, fields.get('domain'))
        else:
            row = sign_up_blocks.add_email_block(g.oauth_user, fields.get('email'),
                                                 fields.get('canonical_email_hash'))
    except sign_up_blocks.BlockRefused as why:
        return _refused(f'Validation failed: {why}')
    return jsonify(ENTITIES[kind](row))


@bp.route('/api/v1/admin/ip_blocks/<int:block_id>', methods=['PUT'])
@require_oauth('admin:write')
def admin_ip_block_update(block_id):
    """An IP block's comment changes; its address, severity and expiry are as PieFed keeps them. A block that a user ban
    made is the ban permission's to change, so it is forbidden here."""
    if not _may_block(True):
        return _forbidden()
    row = db.session.get(IpBan, block_id)
    if row is None:
        return _not_found()
    fields = _fields()
    if fields.get('severity', 'no_access') != 'no_access' or fields.get('expires_in') not in (None, '') or \
            (fields.get('ip') and sign_up_blocks.normalised_ip(fields['ip']) != row.ip_address):
        return _refused('Validation failed: only the comment of an IP block changes')
    if 'comment' in fields:
        try:
            sign_up_blocks.update_ip_block(g.oauth_user, row, str(fields.get('comment') or ''))
        except sign_up_blocks.BlockRefused:
            return _forbidden()
    return jsonify(ip_block(row))


@bp.route('/api/v1/admin/<any(ip_blocks, email_domain_blocks, canonical_email_blocks):kind>/<int:block_id>',
          methods=['DELETE'])
@require_oauth('admin:write')
def admin_block_delete(kind, block_id):
    """Removes an entry of a list. An IP block that a user ban made is the ban permission's to lift, so it is forbidden
    here."""
    if not _may_block(True):
        return _forbidden()
    row = db.session.get(BLOCK_MODELS[kind], block_id)
    if row is None:
        return _not_found()
    try:
        {'ip_blocks': sign_up_blocks.remove_ip_block, 'email_domain_blocks': sign_up_blocks.remove_email_domain_block,
         'canonical_email_blocks': sign_up_blocks.remove_email_block}[kind](g.oauth_user, row)
    except sign_up_blocks.BlockRefused:
        return _forbidden()
    return jsonify({})
