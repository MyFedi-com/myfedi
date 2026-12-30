"""/admin/roles: making, changing and deleting roles, and granting them.

Every page is Admin's alone and every change is a POST with CSRF. The rules themselves are in app/roles.py; these routes
turn forms into its calls and its refusals into form errors or flashed messages.
"""
from datetime import datetime, time

from flask import abort, flash, redirect, request, url_for
from flask_babel import _
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from sqlalchemy import func

from app.extensions import db
from app.admin import bp
from app.admin.forms import ExpiryForm, GrantForm, RoleForm
from app.local_names import local_clause
from app.complimentary import KIND as COMPLIMENTARY
from app.models import Role, RoleGrant, User
from app.tables.member_sites import is_site_role, site_role_ids
from app.tables.payments import Offer, offer_role
from app.permissions import CATALOGUE, SCOPABLE_PERMISSIONS
from app.roles import (RoleError, change_expiry, create_role, delete_role, grant_role, holder_ids, permission_scopes,
                       revoke_grant, update_role)
from app.storefront import domain_rows
from app.utils import admin_required, render_template, safe_redirect_target


def catalogue_groups():
    """The catalogue by area, in its own order: [(group, [Permission, ...]), ...]."""
    groups = {}
    for permission in CATALOGUE:
        groups.setdefault(permission.group, []).append(permission)
    return list(groups.items())


def hosted_domains() -> list[tuple[int, str]]:
    """Every domain with a row, as (id, name), for the forms that limit a permission to some."""
    return [(row.id, row.domain) for row in domain_rows() if row.id is not None]


def role_rows():
    """The list page's rows: Admin first, then every role by name, with what the list shows of each."""
    holders = dict(db.session.execute(db.select(RoleGrant.role_id, func.count(func.distinct(RoleGrant.user_id)))
                                      .group_by(RoleGrant.role_id)).all())
    tiers, sites = tiers_by_role(), set(db.session.scalars(site_role_ids()))
    rows = []
    for role in Role.query.order_by(Role.built_in.desc(), Role.name).all():
        scopes = permission_scopes(role)
        rows.append(dict(role=role, is_site=role.id in sites, permission_count=len(scopes), holders=holders.get(role.id, 0),
                         limited=sum(domains is not None for domains in scopes.values()),
                         tiers=[name for name, _offer_id in tiers.get(role.id, [])]))
    return rows


def tiers_by_role() -> dict[int, list[tuple[str, int]]]:
    """The subscriptions that give each role, by name: role id -> [(name, offer id)]."""
    rows = db.session.execute(db.select(offer_role.c.role_id, Offer).join(Offer, Offer.id == offer_role.c.offer_id)).all()
    tiers: dict[int, list[tuple[str, int]]] = {}
    for role_id, offer in rows:
        name = _('Complimentary membership') if offer.provider_kind == COMPLIMENTARY else offer.title
        tiers.setdefault(role_id, []).append((name, offer.id))
    return {role_id: sorted(given) for role_id, given in tiers.items()}


def submitted_scopes() -> dict[str, set[int] | None]:
    """The role form's permissions: each ticked one, with the domains picked when "Selected domains" is chosen."""
    return {permission: ({int(d) for d in request.form.getlist(f'domains-{permission}') if d.isdigit()}
                         if request.form.get(f'scope-{permission}') == 'selected' else None)
            for permission in request.form.getlist('permissions')}


def grant_rows(grants):
    """Grants as the panels show them, oldest first, each with the forms that change it."""
    users = {u.id: u for u in User.query.filter(User.id.in_({g.user_id for g in grants} |
                                                            {g.granted_by for g in grants if g.granted_by}))}
    roles = {r.id: r for r in Role.query.filter(Role.id.in_({g.role_id for g in grants}))}
    return [dict(grant=grant, user=users.get(grant.user_id), role=roles.get(grant.role_id),
                 granted_by=users.get(grant.granted_by),
                 expiry_form=ExpiryForm(prefix=f'grant{grant.id}',
                                        expires=grant.expires_at.date() if grant.expires_at else None))
            for grant in sorted(grants, key=lambda g: g.id)]


def user_grants_panel(user: User) -> dict:
    """What the Roles panel of /admin/user/<id>/edit needs. Empty for anyone but an admin, whose alone grants are, and
    for a remote account, which holds none.
    """
    if not current_user.is_admin() or not user.is_local():
        return dict(grants=None)
    return dict(grants=grant_rows(RoleGrant.query.filter_by(user_id=user.id).all()),
                grant_form=GrantForm(prefix='grant', formdata=None), revoke_form=FlaskForm(formdata=None))


def expiry_of(day) -> datetime | None:
    """A date picked in a form, as the naive UTC moment that day starts."""
    return datetime.combine(day, time()) if day else None


def role_or_404(role_id: int) -> Role:
    """The role, or a 404."""
    return db.session.get(Role, role_id) or abort(404)


def back_to(default: str) -> str:
    """The page a form named to return to, if it is one of this site's, else `default`."""
    return safe_redirect_target(request.form.get('next') or request.args.get('next'), default)


@bp.route('/permissions', methods=['GET'])
@login_required
@admin_required
def admin_permissions():
    """An older address of the roles page: redirects there."""
    return redirect(url_for('admin.admin_roles'))


@bp.route('/roles', methods=['GET'])
@login_required
@admin_required
def admin_roles():
    """The list of roles."""
    return render_template('admin/roles.html', title=_('Roles'), rows=role_rows())


@bp.route('/roles/<int:role_id>', methods=['GET'])
@login_required
@admin_required
def admin_role(role_id):
    """One role: its permissions, its holders and the subscriptions that give it."""
    role = role_or_404(role_id)
    scopes = permission_scopes(role)
    names = dict(hosted_domains())
    permissions = [dict(permission=p, domains=None if scopes.get(p.name) is None else
                        sorted(names.get(d, f'#{d}') for d in scopes[p.name]))
                   for p in CATALOGUE if p.name in scopes]
    grant_form = GrantForm(prefix='grant')
    return render_template('admin/role.html', title=role.name, role=role, permissions=permissions,
                           is_site=is_site_role(role.id),
                           grants=grant_rows(RoleGrant.query.filter_by(role_id=role.id).all()),
                           grant_form=grant_form, revoke_form=FlaskForm(), tiers=tiers_by_role().get(role.id, []))


def _role_form_page(form, role, scopes, title, confirm=None):
    """The form for a new or an edited role. `confirm` is how many people hold it, when the change to its permissions
    must be confirmed first.
    """
    return render_template('admin/role_form.html', title=title, form=form, role=role, scopes=scopes,
                           groups=catalogue_groups(), scopable=SCOPABLE_PERMISSIONS, domains=hosted_domains(),
                           confirm=confirm)


@bp.route('/roles/new', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_role_new():
    """Make a role, blank or as a copy of the one `?from=` names."""
    form = RoleForm()
    scopes = submitted_scopes()
    if request.method == 'GET':
        source = db.session.get(Role, request.args.get('from', type=int) or 0)
        if source is not None:   # Admin's copy holds every permission, as Admin does
            form.name.data = _('Copy of %(name)s', name=source.name)[:50]
            form.description.data = source.description
            form.listed_publicly.data = source.listed_publicly
            form.listed_on_about.data = source.listed_on_about
            scopes = dict.fromkeys(p.name for p in CATALOGUE) if source.built_in else permission_scopes(source)
    elif form.validate_on_submit():
        try:
            role = create_role(current_user, form.name.data, form.description.data, form.listed_publicly.data, scopes,
                               listed_on_about=form.listed_on_about.data)
        except RoleError as refused:
            form.name.errors.append(str(refused))
        else:
            flash(_('Role created'))
            return redirect(url_for('admin.admin_role', role_id=role.id))
    return _role_form_page(form, None, scopes, _('New role'))


@bp.route('/roles/<int:role_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_role_edit(role_id):
    """Change a role. A change to what a role that people hold may do is shown for a second look before it is saved. The
    built-in Admin role is refused, and a member site's.
    """
    role = role_or_404(role_id)
    if role.built_in:
        flash(_('The built-in Admin role holds every permission and cannot be edited.'), 'error')
        return redirect(url_for('admin.admin_role', role_id=role.id))
    if is_site_role(role.id):
        flash(_('This role belongs to a member site, and cannot be edited.'), 'error')
        return redirect(url_for('admin.admin_role', role_id=role.id))
    form = RoleForm(obj=role) if request.method == 'GET' else RoleForm()
    scopes = permission_scopes(role) if request.method == 'GET' else submitted_scopes()
    if form.validate_on_submit():
        holders = len(holder_ids(role))
        if holders and scopes != permission_scopes(role) and not request.form.get('confirmed'):
            return _role_form_page(form, role, scopes, _('Edit role'), confirm=holders)
        try:
            update_role(current_user, role, form.name.data, form.description.data, form.listed_publicly.data, scopes,
                        listed_on_about=form.listed_on_about.data)
        except RoleError as refused:
            db.session.rollback()
            form.name.errors.append(str(refused))
        else:
            flash(_('Role saved'))
            return redirect(url_for('admin.admin_role', role_id=role.id))
    return _role_form_page(form, role, scopes, _('Edit role'))


@bp.route('/roles/<int:role_id>/delete', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_role_delete(role_id):
    """Delete a role, after a page listing who holds it. The built-in Admin role is refused, and a member site's."""
    role = role_or_404(role_id)
    if role.built_in:
        flash(_('The built-in Admin role cannot be deleted.'), 'error')
        return redirect(url_for('admin.admin_role', role_id=role.id))
    if is_site_role(role.id):
        flash(_('This role belongs to a member site. Unlink the site on the Domains page.'), 'error')
        return redirect(url_for('admin.admin_role', role_id=role.id))
    form = FlaskForm()
    grants = RoleGrant.query.filter_by(role_id=role.id).all()
    if form.validate_on_submit():
        try:
            delete_role(current_user, role, revoke=bool(request.form.get('revoke_all')))
        except RoleError as refused:
            flash(str(refused), 'error')
        else:
            flash(_('Role deleted'))
            return redirect(url_for('admin.admin_roles'))
    return render_template('admin/role_delete.html', title=_('Delete role'), role=role, form=form,
                           grants=grant_rows(grants), tiers=[name for name, _offer_id in tiers_by_role().get(role.id, [])])


def _add_grant(user, role, form, default):
    """Grant `role` to `user` from a posted GrantForm, and go back to the page it was posted from."""
    try:
        grant_role(current_user, user, role, expires_at=expiry_of(form.expires.data))
    except RoleError as refused:
        flash(str(refused), 'error')
    else:
        flash(_('Granted'))
    return redirect(back_to(default))


@bp.route('/roles/<int:role_id>/grants', methods=['POST'])
@login_required
@admin_required
def admin_role_grant(role_id):
    """Grant this role to a local account named by its user name."""
    role = role_or_404(role_id)
    form = GrantForm(prefix='grant')
    default = url_for('admin.admin_role', role_id=role.id)
    if not form.validate_on_submit():
        flash(_('The grant could not be read: %(errors)s', errors=form.errors), 'error')
        return redirect(default)
    name = (form.user.data or '').strip()
    user = User.query.filter(local_clause(User, name), User.deleted.is_(False)).first() if name else None
    if user is None:
        flash(_('There is no local account called "%(name)s".', name=name), 'error')
        return redirect(default)
    return _add_grant(user, role, form, default)


@bp.route('/user/<int:user_id>/grants', methods=['POST'])
@login_required
@admin_required
def admin_user_grant(user_id):
    """Grant a role to this account, from its edit page."""
    user = db.session.get(User, user_id) or abort(404)
    form = GrantForm(prefix='grant')
    default = url_for('admin.admin_user_edit', user_id=user.id)
    role = db.session.get(Role, form.role.data or 0) if form.validate_on_submit() else None
    if role is None:
        flash(_('Choose a role to grant.'), 'error')
        return redirect(default)
    return _add_grant(user, role, form, default)


def grant_or_404(grant_id: int) -> RoleGrant:
    """The grant, or a 404."""
    return db.session.get(RoleGrant, grant_id) or abort(404)


@bp.route('/grants/<int:grant_id>/expiry', methods=['POST'])
@login_required
@admin_required
def admin_grant_expiry(grant_id):
    """Change when a grant ends, or let it last."""
    grant = grant_or_404(grant_id)
    form = ExpiryForm(prefix=f'grant{grant.id}')
    default = url_for('admin.admin_role', role_id=grant.role_id)
    if form.validate_on_submit():
        try:
            change_expiry(current_user, grant, expiry_of(form.expires.data))
        except RoleError as refused:
            flash(str(refused), 'error')
        else:
            flash(_('Expiry saved'))
    else:
        flash(_('The expiry could not be read.'), 'error')
    return redirect(back_to(default))


@bp.route('/grants/<int:grant_id>/revoke', methods=['POST'])
@login_required
@admin_required
def admin_grant_revoke(grant_id):
    """End a grant."""
    grant = grant_or_404(grant_id)
    default = url_for('admin.admin_role', role_id=grant.role_id)
    if FlaskForm().validate_on_submit():
        try:
            revoke_grant(current_user, grant)
        except RoleError as refused:
            flash(str(refused), 'error')
        else:
            flash(_('Revoked'))
    return redirect(back_to(default))
