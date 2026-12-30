"""Roles and grants: the roles a new instance starts with (`flask init-db`), and every change an admin makes to them.

Admin is the one built-in role: it holds every permission and is found by `Role.built_in`, never by its name. Staff is
seeded, not built in: an admin may edit, rename or delete it. Its scopable permissions start out limited to the primary
domain. A role says which domains each of its permissions reaches; a grant only says who holds the role.

The role pages (app/admin/roles_routes.py) and the APIs change roles through here: only an admin may, each change is in
the modlog and holds from the holders' next request. Also which roles a subscription tier carries, and who may say so.
"""
from datetime import datetime

from sqlalchemy import and_, func, or_

from app.extensions import cache, db
from app.api.alpha.views import user_view
from app.complimentary import grant_complimentary
from app.models import ModLog, Role, RoleGrant, RolePermission, RolePermissionDomain, Settings, SiteDomain, User, \
    utcnow
from app.tables.member_sites import is_site_role
from app.tables.payments import MemberSubscription, Offer, PromoCode, offer_role
from app.payments.discounts import DISCOUNT_KINDS
from app.permission_cache import permissions_changed
from app.permissions import BY_NAME, INSTANCE_ONLY_PERMISSIONS, STAFF_PERMISSIONS, STAFF_SCOPABLE_PERMISSIONS, \
    home_domain_id
from app.storefront import domain_rows
from app.tier_roles import offer_roles, role_names_changed, sync_tier_roles
from app.utils import add_to_modlog, set_setting

NAME_LENGTH = 50
RESERVED_NAME = 'admin'   # no role but the built-in one may be called this, in any case


def seed_default_roles() -> dict[str, Role]:
    """Add Admin and Staff to the session, and return them by name. The caller commits. Staff's scopable permissions
    reach the primary domain alone; with no such row yet they reach nowhere, rather than everywhere."""
    admin = Role(name='Admin', built_in=True)
    staff = Role(name='Staff', listed_publicly=True, listed_on_about=True)
    first = db.session.query(SiteDomain.id).filter(SiteDomain.is_primary.is_(True)).scalar()
    for permission in STAFF_PERMISSIONS:
        scoped = permission in STAFF_SCOPABLE_PERMISSIONS
        row = RolePermission(permission=permission, all_domains=not scoped)
        if scoped and first is not None:
            row.domains.append(RolePermissionDomain(permission=permission, site_domain_id=first))
        staff.permissions.append(row)
    db.session.add_all([admin, staff])
    # Migration d6a1f4c8e2b3's marker: this Staff's user administration was given to it, so a downgrade takes it back
    if db.session.get(Settings, 'rbac_staff_gained_user_administration') is None:
        db.session.add(Settings(name='rbac_staff_gained_user_administration', value='true'))
    return {admin.name: admin, staff.name: staff}


class RoleError(Exception):
    """A change the rules refuse, in words to show the admin. `grants` are the grants in the way, if any."""

    def __init__(self, message: str, grants: list[RoleGrant] | None = None):
        super().__init__(message)
        self.grants = grants or []


def holder_ids(role: Role) -> list[int]:
    """The ids of everybody with a grant of the role, one past its expiry included."""
    return list(db.session.scalars(db.select(RoleGrant.user_id).where(RoleGrant.role_id == role.id).distinct()))


def permission_scopes(role: Role) -> dict[str, set[int] | None]:
    """What the role holds: each permission, with the domains it is limited to, or None for every domain."""
    return {row.permission: None if row.all_domains else {d.site_domain_id for d in row.domains}
            for row in role.permissions}


def describe_scopes(scopes: dict[str, set[int] | None]) -> str:
    """For the modlog: each permission, and its domains when it is limited to some."""
    names = {row.id: row.domain for row in domain_rows()}
    return ', '.join(permission if domains is None else
                     f"{permission} ({', '.join(sorted(names.get(d, f'#{d}') for d in domains))})"
                     for permission, domains in sorted(scopes.items()))


def _must_be_admin(actor: User) -> None:
    """Refuse the change unless `actor` is an admin. Every function that changes a role or a grant for somebody calls it
    first.
    """
    if actor is None or not actor.is_admin():
        raise RoleError('Only an admin may change roles or grants.')


def _not_a_sites(role: Role) -> None:
    """A member site's role belongs to the site's owner, with powers that are the same for every site."""
    if is_site_role(role.id):
        raise RoleError('This role belongs to a member site. Link or unlink the site on the Domains page.')


def _clean_name(name: str, role: Role | None = None) -> str:
    """The role name as it is stored. RoleError for an empty, long or taken one, or the built-in role's; `role` is the
    one being renamed.
    """
    name = (name or '').strip()
    if not name:
        raise RoleError('A role needs a name.')
    if len(name) > NAME_LENGTH:
        raise RoleError(f'A role name is at most {NAME_LENGTH} characters.')
    clash = Role.query.filter(func.lower(Role.name) == name.lower())
    if role is not None:
        clash = clash.filter(Role.id != role.id)
    built_in = Role.admin()
    if name.lower() == RESERVED_NAME or (built_in is not None and built_in is not role
                                         and name.lower() == (built_in.name or '').lower()):
        raise RoleError('That name is the built-in Admin role\'s.')
    if clash.first() is not None:
        raise RoleError(f'A role called "{name}" already exists.')
    return name


def _clean_scopes(permissions) -> dict[str, set[int] | None]:
    """`permissions` as {permission: domain ids, or None for every domain}; a plain list means every domain. An
    instance-only permission cannot be limited. A limited one names at least one domain, and only domains that exist.
    """
    scopes = dict(permissions) if isinstance(permissions, dict) else dict.fromkeys(permissions)
    unknown = sorted(permission for permission in scopes if permission not in BY_NAME)
    if unknown:
        raise RoleError(f'There is no such permission: {", ".join(unknown)}.')
    known = {row.id for row in domain_rows()}
    for permission, domains in scopes.items():
        if domains is None:
            continue
        if permission in INSTANCE_ONLY_PERMISSIONS:
            raise RoleError(f'{permission} applies to the whole instance and cannot be limited to domains.')
        if not domains:
            raise RoleError(f'Choose at least one domain for {permission}, or all of them.')
        if not set(domains) <= known:
            raise RoleError('There is no such domain.')
    return scopes


def _write_permissions(role: Role, scopes: dict[str, set[int] | None]) -> None:
    """Add the role's permission rows. Its old ones must be gone from the database first."""
    for permission, domains in sorted(scopes.items()):
        row = RolePermission(permission=permission, all_domains=domains is None)
        for domain_id in sorted(domains or ()):
            row.domains.append(RolePermissionDomain(permission=permission, site_domain_id=domain_id))
        role.permissions.append(row)


def _clean_expiry(expires_at: datetime | None) -> datetime | None:
    """The expiry, refused when it is already past. None is no expiry."""
    if expires_at is not None and expires_at <= utcnow():
        raise RoleError('An expiry must be in the future.')
    return expires_at


def _admins_changed(role: Role) -> None:
    """The `admin_ids` setting lists Admin's holders for every request (app/request_hooks.py); emptied, the next request
    reads them afresh.
    """
    if role.built_in:
        set_setting('admin_ids', None)


def _shown_changed() -> None:
    """user_view is cached for ten minutes, with its `is_admin` in it: emptied, so the next request sees the change."""
    cache.delete_memoized(user_view)


def _log(action: str, actor: User, *, role_name: str, role: Role | None = None, target: User | None = None,
         reason: str = '') -> None:
    """Add the modlog entry of a change, linked to the person it is about, else to the role."""
    if target is not None:
        link, link_text = f'u/{target.link()}', target.display_name()
    else:
        link, link_text = (f'admin/roles/{role.id}' if role is not None else ''), role_name
    add_to_modlog(action, actor=actor, target_user=target, reason=reason, link=link, link_text=link_text)


def create_role(actor: User, name: str, description: str, listed_publicly: bool, permissions, *,
                listed_on_about: bool = False) -> Role:
    """Make a role holding `permissions`, each on the domains given with it. Nobody holds it until it is granted."""
    _must_be_admin(actor)
    scopes = _clean_scopes(permissions)
    role = Role(name=_clean_name(name), description=(description or '').strip()[:512],
                listed_publicly=bool(listed_publicly), listed_on_about=bool(listed_on_about))
    _write_permissions(role, scopes)
    db.session.add(role)
    db.session.commit()
    _log('create_role', actor, role_name=role.name, role=role, reason=describe_scopes(scopes))
    return role


def update_role(actor: User, role: Role, name: str, description: str, listed_publicly: bool, permissions, *,
                listed_on_about: bool | None = None) -> Role:
    """Replace the role's name, description, listing and permissions, each with the domains it reaches. Whether its
    holders are named as moderators is kept unless `listed_on_about` is given."""
    _must_be_admin(actor)
    if role.built_in:
        raise RoleError('The built-in Admin role holds every permission and cannot be edited.')
    _not_a_sites(role)
    name = _clean_name(name, role)
    scopes = _clean_scopes(permissions)
    role.permissions.clear()
    db.session.flush()   # the old rows go before rows with the same keys arrive
    role.name, role.description, role.listed_publicly = name, (description or '').strip()[:512], bool(listed_publicly)
    if listed_on_about is not None:
        role.listed_on_about = bool(listed_on_about)
    _write_permissions(role, scopes)
    db.session.commit()
    permissions_changed(*holder_ids(role))
    _shown_changed()
    _log('edit_role', actor, role_name=role.name, role=role, reason=describe_scopes(scopes))
    return role


def delete_role(actor: User, role: Role, revoke: bool) -> None:
    """Delete the role. With grants, only when `revoke` confirms revoking them all, in the same transaction."""
    _must_be_admin(actor)
    if role.built_in:
        raise RoleError('The built-in Admin role cannot be deleted.')
    _not_a_sites(role)
    grants = RoleGrant.query.filter_by(role_id=role.id).order_by(RoleGrant.id).all()
    if grants and not revoke:
        raise RoleError(f'This role has {len(grants)} grant(s); confirm revoking them to delete it.', grants)
    holders = {user.id: user for user in User.query.filter(User.id.in_({grant.user_id for grant in grants}))}
    name, revoked = role.name, [holders[grant.user_id] for grant in grants]
    for grant in grants:
        db.session.delete(grant)
    db.session.flush()   # before the role: nothing tells the session the grants depend on it
    role.permissions.clear()
    db.session.flush()
    db.session.delete(role)
    db.session.commit()
    permissions_changed(*holders)
    _shown_changed()
    for user in revoked:
        _log('revoke_role', actor, role_name=name, target=user, reason=f'{name} (role deleted)')
    _log('delete_role', actor, role_name=name)


def grant_role(actor: User, user: User, role: Role, expires_at: datetime | None = None) -> RoleGrant:
    """Grant the role to a local account, until `expires_at` if given. One held through a subscription becomes the
    admin's own grant, which the subscription's end no longer takes away. The built-in Admin role brings complimentary
    membership with it.
    """
    _must_be_admin(actor)
    if user is None or not user.is_local():
        raise RoleError('Roles are granted to local accounts only.')
    _not_a_sites(role)
    expires_at = _clean_expiry(expires_at)
    grant = RoleGrant.query.filter_by(user_id=user.id, role_id=role.id).first()
    if grant is not None and not grant.via_tier:
        raise RoleError(f'{user.user_name} already holds {role.name}.')
    if grant is not None:
        grant.via_tier, grant.granted_by, grant.granted_at, grant.expires_at = False, actor.id, utcnow(), expires_at
    else:
        grant = RoleGrant(user_id=user.id, role_id=role.id, granted_by=actor.id, expires_at=expires_at)
        db.session.add(grant)
    if role.built_in:   # every admin holds complimentary membership, and its roles
        grant_complimentary(user)
        sync_tier_roles(user)
    db.session.commit()
    permissions_changed(user.id)
    _admins_changed(role)
    _shown_changed()
    _log('grant_role', actor, role_name=role.name, target=user,
         reason=role.name + (f', until {expires_at:%Y-%m-%d %H:%M} UTC' if expires_at else ''))
    return grant


def _not_through_a_tier(grant: RoleGrant) -> None:
    """A grant a subscription tier made is the tier's to end."""
    if grant.via_tier:
        raise RoleError('This role is held through a subscription. Take it off the subscription, or end the '
                        'subscription.')


def change_expiry(actor: User, grant: RoleGrant, expires_at: datetime | None) -> RoleGrant:
    """Give a grant another end, or none. Not for one held through a subscription."""
    _must_be_admin(actor)
    _not_through_a_tier(grant)
    grant.expires_at = _clean_expiry(expires_at)
    db.session.commit()
    permissions_changed(grant.user_id)
    role, user = db.session.get(Role, grant.role_id), db.session.get(User, grant.user_id)
    _admins_changed(role)
    _shown_changed()
    _log('change_grant_expiry', actor, role_name=role.name, target=user,
         reason=f'{role.name}: ' + (f'until {expires_at:%Y-%m-%d %H:%M} UTC' if expires_at else 'no expiry'))
    return grant


def revoke_grant(actor: User, grant: RoleGrant) -> None:
    """Take a grant away. An admin may not revoke their own Admin grant, against accidents; another admin, or user 1,
    may.
    """
    _must_be_admin(actor)
    _not_through_a_tier(grant)
    role, user = db.session.get(Role, grant.role_id), db.session.get(User, grant.user_id)
    if role.built_in and grant.user_id == actor.id and actor.id != 1:
        raise RoleError('You cannot revoke your own Admin grant; another admin can.')
    db.session.delete(grant)
    db.session.commit()
    permissions_changed(user.id)
    _admins_changed(role)
    _shown_changed()
    _log('revoke_role', actor, role_name=role.name, target=user, reason=role.name)


def remove_expired_grants() -> int:
    """Delete the grants past their expiry, each with a modlog entry; `flask send-queue` runs this. The checks already
    ignore them. No admin did it, so the entry names none. Answers how many went.
    """
    expired = RoleGrant.query.filter(RoleGrant.expires_at <= utcnow()).order_by(RoleGrant.id).all()
    if not expired:
        return 0
    holders, built_in = set(), False
    for grant in expired:
        role, user = db.session.get(Role, grant.role_id), db.session.get(User, grant.user_id)
        db.session.add(ModLog(type='admin', action='grant_expired', target_user_id=user.id, reason=role.name,
                              link=f'u/{user.link()}', link_text=user.display_name(), public=False,
                              site_domain_id=home_domain_id(user)))
        holders.add(user.id)
        built_in = built_in or role.built_in
        db.session.delete(grant)
    db.session.flush()
    for user_id in holders:   # an admin's grant that ran out, of a role a tier they hold gives
        sync_tier_roles(db.session.get(User, user_id))
    db.session.commit()
    permissions_changed(*holders)
    _shown_changed()
    if built_in:
        set_setting('admin_ids', None)
    return len(expired)


@role_names_changed.connect
def _tier_roles_changed(_user) -> None:
    """Signal receiver: a subscription gave or ended a role that shows beside names."""
    _shown_changed()


def _held_scopes(actor: User) -> dict[str, set[int] | None]:
    """Every permission `actor` holds for good, with the domains it reaches (None: every domain): through an admin's
    grant with no end. One held until a date, or through a tier, would outlast itself once attached to a tier.
    """
    held: dict[str, set[int] | None] = {}
    roles = Role.query.join(RoleGrant, RoleGrant.role_id == Role.id) \
        .filter(RoleGrant.user_id == actor.id, RoleGrant.expires_at.is_(None), RoleGrant.via_tier.is_(False)) \
        .order_by(Role.id).all()
    for role in roles:
        for permission, domains in permission_scopes(role).items():
            if permission not in held:
                held[permission] = None if domains is None else set(domains)
            elif held[permission] is not None:
                held[permission] = None if domains is None else held[permission] | domains
    return held


def may_attach(actor: User, role: Role) -> bool:
    """Whether `actor` may put `role` on a tier or take it off one: never Admin or a member site's;
    an admin any other; anybody else only a role whose every permission they hold, on at least the domains it reaches.
    Otherwise a monetization manager could give a tier a power they lack and a gift code for it to themselves.
    """
    if role.built_in or is_site_role(role.id):
        return False
    if actor.is_admin():
        return True
    held = _held_scopes(actor)
    for permission, domains in permission_scopes(role).items():
        if permission not in held:
            return False
        if held[permission] is not None and (domains is None or not domains <= held[permission]):
            return False
    return True


def set_offer_roles(actor: User, offer: Offer, roles) -> int:
    """Make `roles` the ones `offer` carries and give or end them for its members now. Only a subscription carries
    roles; each role added or taken away must be one `actor` may attach. Answers how many codes reaching it were turned
    off, as their makers may no longer hand it out.
    """
    if offer.kind != 'subscription':
        raise RoleError('Only a subscription carries roles.')
    before = {role.id: role for role in offer_roles(offer)}
    after = {role.id: role for role in roles}
    for role in [*after.values(), *before.values()]:
        if role.built_in:
            raise RoleError('The built-in Admin role cannot be given by a subscription.')
    for role_id in sorted(before.keys() ^ after.keys()):
        role = after.get(role_id) or before[role_id]
        if not may_attach(actor, role):
            raise RoleError(f'You do not hold every permission of {role.name}, on every domain it reaches.')
    if before.keys() == after.keys():
        return 0
    db.session.execute(offer_role.delete().where(offer_role.c.offer_id == offer.id))
    if after:
        db.session.execute(offer_role.insert(), [{'offer_id': offer.id, 'role_id': role_id} for role_id in after])
    db.session.flush()
    turned_off = codes_off(offer) if after.keys() - before.keys() else 0
    for user in _members_of(offer):
        sync_tier_roles(user)
    db.session.commit()
    _log('edit_offer_roles', actor, role_name=offer.title,
         reason=f'{offer.title}: ' + (', '.join(sorted(role.name for role in after.values())) or 'no roles') +
         (f'; {turned_off} code(s) turned off' if turned_off else ''))
    return turned_off


def codes_off(offer: Offer) -> int:
    """Turn off the codes that hand `offer` out (a gift of it, or a discount for it or for any offer) whose maker may
    not manage it now that it carries more: they would hand out its new role for a manager who couldn't. A member's
    referral code is not one of these. Returns how many.
    """
    codes = PromoCode.query.filter(PromoCode.active.is_(True), PromoCode.owner_id.is_(None),
                                   or_(PromoCode.offer_id == offer.id,
                                       and_(PromoCode.offer_id.is_(None), PromoCode.kind.in_(DISCOUNT_KINDS)))).all()
    makers = {user.id: user for user in User.query.filter(User.id.in_({code.created_by for code in codes}))}
    count = 0
    for code in codes:
        maker = makers.get(code.created_by)
        if maker is None or not may_manage_offer(maker, offer):
            code.active = False
            count += 1
    return count


def _members_of(offer: Offer) -> list[User]:
    """Everybody with an active subscription to `offer`, or a grant through a tier (which it may have given)."""
    from_offer = db.session.query(MemberSubscription.user_id).filter_by(offer_id=offer.id, status='active')
    through_tiers = db.session.query(RoleGrant.user_id).filter(RoleGrant.via_tier.is_(True))
    return User.query.filter(User.id.in_(from_offer.union(through_tiers))).order_by(User.id).all()


def may_manage_offer(actor: User, offer: Offer) -> bool:
    """Whether `actor` may reprice `offer`, hand it out (gift, discount, referral benefit, complimentary) or remove it:
    a tier carrying a role they could not attach is Admin's alone, or they could give themselves its role. So is one that
    includes a site, whose owner's role only an admin gives (app.member_sites).
    """
    return (actor.is_admin() or not offer.includes_site) and all(may_attach(actor, role) for role in offer_roles(offer))
