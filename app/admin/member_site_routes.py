"""/admin/domains/<id>/member: giving a hosted domain to the member who is to run it, and taking it back.

Reached from the Domains page. Both need `manage domains`, and linking an admin too, as it grants a role; the rules are
in app/member_sites.py. `register` adds the pages to the admin blueprint, which app.admin passes in: a module that
imported the blueprint from there would join that package's import cycle.
"""
from flask import abort, flash, redirect, url_for
from flask_babel import _
from flask_login import current_user, login_required
from flask_wtf import FlaskForm

from app.admin.forms import LinkSiteForm
from app.extensions import db
from app.local_names import local_clause
from app.member_sites import SITE_OWNER_PERMISSIONS, SiteRefused, domain_refusal, link_site, unlink_site
from app.models import SiteDomain, User
from app.permissions import BY_NAME
from app.tables.member_sites import MemberSite
from app.utils import permission_required, render_template


@login_required
@permission_required('manage domains')
def admin_domain_member(domain_id):
    """Link a domain to the member named, after saying what that lets them do."""
    if not current_user.is_admin():
        return redirect(url_for('auth.permission_denied'))
    domain = db.session.get(SiteDomain, domain_id) or abort(404)
    form = LinkSiteForm()
    refusal = domain_refusal(domain)
    if refusal is None and form.validate_on_submit():
        name = form.member.data.strip()
        user = User.query.filter(local_clause(User, name), User.deleted.is_(False)).first()
        if user is None:
            form.member.errors.append(_('There is no local account called "%(name)s".', name=name))
        else:
            try:
                link_site(current_user, user, domain, form.own_name.data)
            except SiteRefused as refused:
                form.member.errors.append(str(refused))
            else:
                flash(_('%(name)s runs %(domain)s now.', name=user.display_name(), domain=domain.domain))
                return redirect(url_for('admin.admin_domains'))
    return render_template('admin/domain_member.html', title=_('Link %(domain)s to a member', domain=domain.domain),
                           form=form, refusal=refusal, powers=[BY_NAME[name] for name in SITE_OWNER_PERMISSIONS])


@login_required
@permission_required('manage domains')
def admin_domain_member_unlink(domain_id):
    """Take a domain from the member who runs it."""
    site = MemberSite.query.filter_by(site_domain_id=domain_id).first() or abort(404)
    if FlaskForm().validate_on_submit():
        unlink_site(current_user, site)
        flash(_('The domain is no longer a member site.'))
    return redirect(url_for('admin.admin_domains'))


def register(blueprint) -> None:
    """Add the pages to `blueprint`, the admin one."""
    blueprint.add_url_rule('/domains/<int:domain_id>/member', view_func=admin_domain_member, methods=['GET', 'POST'])
    blueprint.add_url_rule('/domains/<int:domain_id>/member/unlink', view_func=admin_domain_member_unlink,
                           methods=['POST'])
