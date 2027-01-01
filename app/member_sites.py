"""Member sites: a hosted domain that a subscription lets a member run.

An offer may include a site (`Offer.includes_site`). An admin links a hosted domain to a member who holds such an offer,
which makes a role for that domain alone, with the powers in SITE_OWNER_PERMISSIONS. The member holds that role as they
hold any role of a tier (app.tier_roles): it comes and goes with the subscription, grace included. The admin pages for it
are in app/admin/member_site_routes.py.
"""
from itertools import chain, count

from flask_babel import _
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import Role, RoleGrant, RolePermission, RolePermissionDomain, SiteDomain, User
from app.permission_cache import permissions_changed
from app.permissions import user_access
from app.roles import codes_off
from app.tables.domain_check import begin_setup, end_setup
from app.tables.member_sites import MemberSite, SiteRefused
from app.tables.payments import MemberSubscription, Offer
from app.tier_roles import role_names_changed, sync_tier_roles
from app.utils import add_to_modlog

# What the owner of a member site may do, on that domain only. Never running code, email addresses, other domains, or
# the accounts of members, who pay the instance: tests/test_member_sites.py says why each other permission is not here.
SITE_OWNER_PERMISSIONS = (
    'edit domain branding', 'edit domain settings', 'create local communities', 'administer all communities',
    'administer communities pages', 'moderate all communities', 'remove and restore content', 'turn comments off',
    'view modlog', 'silence users', 'shown as admin')
ROLE_NAME_LENGTH = 50


def domain_refusal(domain: SiteDomain) -> str | None:
    """Why `domain` can be no member's site, or None. The primary and the default domain carry the whole instance, and
    an onion's accounts never leave it."""
    if domain.is_primary:
        return _('The primary domain cannot be a member site.')
    if domain.is_default:
        return _('The default domain cannot be a member site: the other domains take their settings from it.')
    if domain.is_onion:
        return _('An onion domain cannot be a member site.')
    site = MemberSite.query.filter_by(site_domain_id=domain.id).first()
    if site is not None and site.owner_id is not None:
        return _('This domain is a member site already. Unlink it first.')
    return None


def _member_refusal(user: User) -> str | None:
    """Why `user` cannot be given a site, or None. Their subscription stays locked until the caller commits, so that one
    ending at the same moment ends either before this looks, or after the site is there to be taken away."""
    if not user.is_local() or user.deleted or user.banned:
        return _('Only a local account in good standing can have a site.')
    if MemberSite.query.filter_by(owner_id=user.id).first() is not None:
        return _('%(name)s has a site already.', name=user.display_name())
    held = db.session.execute(
        select(MemberSubscription.id).join(Offer, Offer.id == MemberSubscription.offer_id)
        .where(MemberSubscription.user_id == user.id, MemberSubscription.status == 'active', Offer.includes_site)
        .with_for_update()).first()
    if held is None:
        return _('%(name)s has no active subscription that includes a site.', name=user.display_name())
    return None


def _role_name(domain: SiteDomain) -> str:
    """A name for the site's role that no role has: after the domain, or by number where that is too long or taken."""
    numbered = map(f'Owner of site {domain.id}-{{}}'.format, count(1))
    return next(name for name in chain([f'Owner of {domain.domain}'], numbered) if len(name) <= ROLE_NAME_LENGTH and
                Role.query.filter(func.lower(Role.name) == name.lower()).first() is None)


def _owner_role(domain: SiteDomain) -> Role:
    """The new role of `domain`'s owner: SITE_OWNER_PERMISSIONS on that domain, shown to nobody."""
    role = Role(name=_role_name(domain), description=f'Runs {domain.domain}, through a subscription'[:512])
    for permission in SITE_OWNER_PERMISSIONS:
        role.permissions.append(RolePermission(permission=permission, all_domains=False, domains=[
            RolePermissionDomain(permission=permission, site_domain_id=domain.id)]))
    db.session.add(role)
    db.session.flush()
    return role


def _remove(site: MemberSite) -> list[int]:
    """Delete the site with its role and every grant of it, and return who held it. The caller commits, then calls
    `permissions_changed` for them."""
    role = db.session.get(Role, site.role_id)
    grants = RoleGrant.query.filter_by(role_id=role.id).all()
    holders = [grant.user_id for grant in grants]
    for grant in grants:
        db.session.delete(grant)
    end_setup(site.site_domain_id)
    db.session.delete(site)
    db.session.flush()   # before the role: nothing tells the session that these rows depend on it
    db.session.delete(role)
    db.session.flush()
    return holders


def link_site(actor: User, user: User, domain: SiteDomain, own_name: bool = False) -> MemberSite:
    """Give `domain` to `user` to run, while their subscription includes a site. Only an admin may, as this grants a
    role. `own_name` records that the member holds the name's registration, and gives them a code to publish in its DNS
    (app.domain_check). Raises SiteRefused, and commits.
    """
    if not actor.is_admin():
        raise SiteRefused(_('Only an admin may link a domain to a member.'))
    refusal = domain_refusal(domain) or _member_refusal(user)
    if refusal is not None:
        raise SiteRefused(refusal)
    try:
        ownerless = MemberSite.query.filter_by(site_domain_id=domain.id).first()
        if ownerless is not None:
            _remove(ownerless)
        site = MemberSite(owner_id=user.id, site_domain_id=domain.id, role_id=_owner_role(domain).id, own_name=own_name)
        db.session.add(site)
        begin_setup(domain.id, own_name)
        db.session.flush()
        sync_tier_roles(user)
        db.session.commit()
    except IntegrityError:   # another admin linked the domain or the member at the same moment
        db.session.rollback()
        raise SiteRefused(_('Another admin has just linked this domain or this member. Look at it again.')) from None
    permissions_changed(user.id)
    add_to_modlog('link_site', actor=actor, target_user=user, reason=domain.domain, link=f'u/{user.link()}',
                  link_text=user.display_name())
    return site


def unlink_site(actor: User, site: MemberSite) -> None:
    """Take the site from its owner, at once and for good: its role goes too. The domain, its communities and its
    members stay. For holders of `manage domains`. Raises SiteRefused, and commits."""
    if not user_access('manage domains', actor.id):
        raise SiteRefused(_('You may not unlink a domain from a member.'))
    owner = db.session.get(User, site.owner_id) if site.owner_id is not None else None
    domain = db.session.get(SiteDomain, site.site_domain_id)
    holders = _remove(site)
    db.session.commit()
    permissions_changed(*holders)
    role_names_changed.send(owner)
    add_to_modlog('unlink_site', actor=actor, target_user=owner, reason=domain.domain,
                  link=f'u/{owner.link()}' if owner else 'admin/domains',
                  link_text=owner.display_name() if owner else domain.domain)


def offer_site_changed(actor: User, offer: Offer) -> int:
    """Call after `offer` starts or stops including a site: gives or ends the role of every site owner subscribed to it,
    and turns off the codes that would now hand out a site for a manager who is no admin. Commits, and answers how many
    codes that was.
    """
    db.session.flush()
    turned_off = codes_off(offer) if offer.includes_site else 0
    owners = User.query.join(MemberSite, MemberSite.owner_id == User.id) \
        .join(MemberSubscription, MemberSubscription.user_id == User.id) \
        .filter(MemberSubscription.offer_id == offer.id, MemberSubscription.status == 'active').order_by(User.id).all()
    for owner in owners:
        sync_tier_roles(owner)
    db.session.commit()
    add_to_modlog('edit_offer_roles', actor=actor, reason=f'{offer.title}: ' + (
        'includes a site' if offer.includes_site else 'no longer includes a site') + (
        f'; {turned_off} code(s) turned off' if turned_off else ''), link='admin/payments', link_text=offer.title)
    return turned_off
