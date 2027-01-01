"""What the check of each hosted domain last found: does it point here, and has it worked."""
from __future__ import annotations

import secrets

from flask import current_app

from app.clock import utcnow
from app.extensions import db


class DomainCheck(db.Model):
    """One hosted domain's check: one row for each domain, made by its first check or by linking it to a member.

    app.domain_check writes it every minute and app.domain_status puts it into words. `dns_right_at` is when everything
    asked of its DNS was first right, which is what lets it have a certificate (app.tls_check), and `worked_at` when a
    visit over HTTPS first succeeded: neither is ever taken back. `lost_since`, `code_missing_since` and `unknown_since`
    are set only while it is so. `problem`, `problem_name` and `detail` are what is wrong now, with which name, and the
    address seen. `www` says whether its `www.` is asked for, None before that is known.

    `code` is what the member who brought the name must keep in a TXT record, None for a name the instance holds.
    `proved_at` is when it was first seen there: until then they do not administer the domain (app.tier_roles).
    `started_at` is when staff began to wait for it to work, and `staff_told_at` when they were told that it does not.
    `uncertified_at` is the last visit that found no valid certificate.
    """
    __tablename__ = 'domain_check'
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', name='fk_domain_check_site_domain_id',
                                                         ondelete='CASCADE'), primary_key=True, autoincrement=False)
    checked_at = db.Column(db.DateTime)
    problem = db.Column(db.String(20))
    problem_name = db.Column(db.String(260))
    detail = db.Column(db.String(50))
    www = db.Column(db.Boolean)
    dns_right_at = db.Column(db.DateTime)
    worked_at = db.Column(db.DateTime)
    lost_since = db.Column(db.DateTime)
    code_missing_since = db.Column(db.DateTime)
    unknown_since = db.Column(db.DateTime)
    uncertified_at = db.Column(db.DateTime)
    code = db.Column(db.String(32))
    proved_at = db.Column(db.DateTime)
    started_at = db.Column(db.DateTime)
    staff_told_at = db.Column(db.DateTime)

    @property
    def proved(self) -> bool:
        """Whether the member who runs the domain may: the instance holds the name, or they have shown that it is theirs."""
        return self.code is None or self.proved_at is not None

    @property
    def ready(self) -> bool:
        """Whether the domain works and its member may run it."""
        return self.worked_at is not None and self.proved


def begin_setup(site_domain_id: int, own_name: bool) -> None:
    """A member is to run the domain: give them a code where they brought the name, and start the wait where the
    instance holds it and it does not work yet. For a name they brought, the wait starts once its DNS is right. An
    instance that checks no domains takes the admin's word that the name is theirs. In the caller's transaction."""
    row = db.session.get(DomainCheck, site_domain_id)
    if row is None:
        row = DomainCheck(site_domain_id=site_domain_id)
        db.session.add(row)
    row.code = secrets.token_hex(16) if own_name else None
    row.proved_at = utcnow() if own_name and not current_app.config['SITE_ADDRESSES'] else None
    row.code_missing_since = row.staff_told_at = None
    row.started_at = None if own_name or row.worked_at is not None else utcnow()


def end_setup(site_domain_id: int) -> None:
    """Nobody runs the domain now: no code is asked for, and nobody waits. In the caller's transaction."""
    row = db.session.get(DomainCheck, site_domain_id)
    if row is not None:
        row.code = row.proved_at = row.code_missing_since = row.started_at = row.staff_told_at = None


def is_proved(site_domain_id: int) -> bool:
    """Whether the member who runs the domain may (DomainCheck.proved); a domain never checked or linked needs no proof."""
    row = DomainCheck.query.filter_by(site_domain_id=site_domain_id).first()
    return row is None or row.proved
