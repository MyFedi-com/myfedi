"""E-mail domains and addresses that may not sign up."""
from __future__ import annotations

import app.email_address as email_address
from app.clock import utcnow
from app.extensions import db, cache


class EmailDomainBlock(db.Model):
    """An e-mail domain an admin refuses, and every domain under it (app.shared.sign_up_blocks)."""
    __tablename__ = 'email_domain_block'
    id = db.Column(db.Integer, primary_key=True)
    domain = db.Column(db.String(255), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class CanonicalEmailBlock(db.Model):
    """An e-mail address an admin refuses in every spelling, kept only as the SHA-256 digest of its canonical form
    (app.shared.sign_up_blocks.canonical_email)."""
    __tablename__ = 'canonical_email_block'
    id = db.Column(db.Integer, primary_key=True)
    canonical_email_hash = db.Column(db.String(64), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


@cache.memoize(timeout=30)
def any_email_blocks() -> bool:
    """Whether an admin blocks any e-mail domain or address: a site with none asks nothing more of a sign-in."""
    return db.session.query(EmailDomainBlock.id).first() is not None or \
        db.session.query(CanonicalEmailBlock.id).first() is not None


def _blocked(domain: str | None, digest: str | None) -> bool:
    if domain is None or not any_email_blocks():
        return False
    domains = email_address.domain_and_parents(domain)
    if db.session.query(EmailDomainBlock.id).filter(EmailDomainBlock.domain.in_(domains)).first() is not None:
        return True
    return digest is not None and \
        db.session.query(CanonicalEmailBlock.id).filter_by(canonical_email_hash=digest).first() is not None


def email_refused(address) -> bool:
    """Whether `address` may not be taken at sign-up or as a new address: one that does not parse or reads differently
    under IDNA2003 (app.email_address.sign_up_domain), or one an admin blocks by its domain, a domain above it, or the
    address itself. None or '' is no address, which the forms refuse on their own."""
    if not isinstance(address, str) or not address.strip():
        return False
    domain = email_address.sign_up_domain(address)
    return domain is None or _blocked(domain, email_address.canonical_hash(address))


def user_email_refused(user) -> bool:
    """Whether `user` (local) may not sign in, or act through a session or a token, because an admin blocks their
    address, read from its stored normal form (an address that does not parse leniently, never let through); never the
    first account, as no ban stops it."""
    if user.id == 1 or user.ap_id is not None or not user.email:
        return False
    domain = user.email_normal_domain or email_address.stored_domain(user.email)
    return _blocked(domain, user.email_canonical_hash or email_address.canonical_hash(user.email))
