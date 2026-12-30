"""Hosted domains that a subscription lets a member run: the member sites."""
from __future__ import annotations

from sqlalchemy import select

from app.clock import utcnow
from app.extensions import db

ACTIVE = 'active'
FROZEN = 'frozen'
KEPT = 'kept'
CANCELLED = 'cancelled'
UNPAID = 'unpaid'


class SiteRefused(ValueError):
    """Why a member site cannot be linked, unlinked or corrected, in words for the admin who asked."""


class MemberSite(db.Model):
    """One hosted domain and the member who runs it: at most one for each member, and one owner for each domain.

    `role_id` is a role of its own, whose permissions reach this domain alone. app.member_sites makes and removes the row
    with its role; app.tier_roles grants the role while the owner's subscription includes a site. A site whose owner's
    account is gone has no `owner_id`.

    `state`: ACTIVE while its owner administers it; FROZEN once their subscription has ended, and theirs again if they
    renew in time; KEPT when they did not, and the instance's own admins run it. `ended_because` is CANCELLED or
    UNPAID. `last_day` is the last day on which the owner may renew, set when the site freezes, so that changing the
    setting moves nobody's date; `told` is the last stage of the freeze that the owner was told of
    (app.member_site_states, which moves a site between the states). `own_name` says that the member brought the name, so the instance does not hold its registration.
    """
    __tablename__ = 'member_site'
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_member_site_owner_id', ondelete='SET NULL'),
                         unique=True)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', name='fk_member_site_site_domain_id',
                                                         ondelete='CASCADE'), nullable=False, unique=True)
    role_id = db.Column(db.Integer, db.ForeignKey('role.id', name='fk_member_site_role_id'), nullable=False, unique=True)
    state = db.Column(db.String(10), nullable=False, default=ACTIVE, server_default=ACTIVE)
    ended_because = db.Column(db.String(10))
    own_name = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    frozen_at = db.Column(db.DateTime)
    kept_at = db.Column(db.DateTime)
    last_day = db.Column(db.Date)
    told = db.Column(db.String(10))


def site_role_ids():
    """A subquery of every member site's own role, for a query that must take only those roles or leave them out."""
    return select(MemberSite.role_id)


def is_site_role(role_id: int) -> bool:
    """Whether the role is a member site's own: made with the site, held by its owner alone, and changed by nobody."""
    return db.session.query(MemberSite.id).filter_by(role_id=role_id).first() is not None
