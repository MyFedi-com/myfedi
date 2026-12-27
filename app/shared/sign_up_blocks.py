"""The addresses and e-mail domains an admin refuses (Mastodon's `ip_blocks`, `email_domain_blocks` and
`canonical_email_blocks`), for the admin's sign-up blocks page and every API.

- **IP blocks** are PieFed's IP bans (`IpBan`), which a ban with "ban IP address" makes too. One blocks a single
  address: an account cannot be made from it (one made is banned at once) and nobody signs in from it
  (`app.utils.user_ip_banned`, which the logins and sign-ups ask).
- **E-mail domain blocks** (`EmailDomainBlock`) refuse an address at that domain or under it.
- **E-mail address blocks** (`CanonicalEmailBlock`) refuse one address in every spelling that reaches the same box:
  lower case, with dots and anything after a `+` taken out of its local part, kept only as a SHA-256 digest, as
  Mastodon keeps them.

An address refused by either is refused at sign-up (the web form, every API, connected-account sign-up), when an
account changes its address, at sign-in, and for a live session or token (as a ban is: `app.models.user_email_refused`);
the first account never is (as a ban never stops it). Each address is compared in one normal form, its domain in IDNA
(app.email_address); at sign-up an address whose domain cannot be read is refused.

Managing them is 'manage blocklists', which reaches every domain (these lists do). Nobody may block their own address,
nor make a block that would shut out an account they may not act on (an admin, the first account, a role holder but
for an admin acting: app/permissions.py's hierarchy). An IP ban a user ban made is lifted with 'ban users', as the
web's unban is (`IpBan.source`).
"""
import re

from flask_babel import _
from sqlalchemy import func, or_

from app.extensions import cache, db
from app.email_address import canonical_email, canonical_hash, domain_and_parents, normalised_domain, \
    normalised_ip, split_address
from app.models import IP_BAN_FROM_SIGN_UP_BLOCK, IpBan, User
from app.tables.email_blocks import CanonicalEmailBlock, EmailDomainBlock, any_email_blocks, email_refused, \
    user_email_refused
from app.permissions import holds_any_grant, may_act_on_user, user_access
from app.utils import add_to_modlog, banned_ip_addresses

PERMISSION = 'manage blocklists'
BAN_PERMISSION = 'ban users'   # an IP ban a user ban made is lifted as the ban is (the web's unban)
COMMENT_MAX = 150   # IpBan.notes
_HASH = re.compile(r'[0-9a-f]{64}')

__all__ = ('canonical_email', 'canonical_hash', 'normalised_domain', 'normalised_ip', 'email_blocked',
           'user_email_blocked')


class BlockRefused(Exception):
    """Why a block cannot be made, worded for the person asking."""


def may_manage(actor: User) -> bool:
    """Whether `actor` holds the permission to manage these lists."""
    return user_access(PERMISSION, actor.id)


# One normal form for both sides (app.email_address), and the model layer's rule, which the session loader and the token
# checks ask too

email_blocked = email_refused
user_email_blocked = user_email_refused


def _forget_email_cache():
    """Make every worker ask again whether any e-mail block exists; call it after each change."""
    cache.delete_memoized(any_email_blocks)


def _protected(actor: User, person: User) -> bool:
    """Whether `actor` may not shut `person` out (the hierarchy of app/permissions.py): the first account, an admin,
    anyone the actor may not act on, and, but for an admin acting, anyone holding a role."""
    return person.id == 1 or person.is_admin() or not may_act_on_user(actor, person, PERMISSION) or \
        (holds_any_grant(person.id) and not actor.is_admin())


def _refuse_if_protected(actor: User, people) -> None:
    """Raise BlockRefused when a block would shut out anyone `actor` may not act on."""
    for person in people:
        if _protected(actor, person):
            raise BlockRefused(_('It would shut out %(name)s, whom you may not act on', name=person.user_name))


def _local_accounts():
    """The local accounts not deleted, as a query."""
    return User.query.filter(User.ap_id.is_(None), User.deleted.is_(False))


def _accounts_at(domain: str):
    """The local accounts whose kept domain (`User.email_normal_domain`, the matcher's own normal form) is `domain` or under
    it: exactly those `user_email_refused` would stop. `domain` is normalised, so holds no LIKE wildcard."""
    return _local_accounts().filter(or_(User.email_normal_domain == domain, User.email_normal_domain.like(f'%.{domain}')))


def _accounts_with_digest(digest: str):
    """The local accounts whose address has this canonical digest: exactly those a block of it would stop."""
    return _local_accounts().filter(User.email_canonical_hash == digest)


def _accounts_from(ip: str):
    """The accounts last seen at `ip`, in any spelling of it (an account's address is kept as it came)."""
    candidates = User.query.filter(User.deleted.is_(False),
                                   or_(User.ip_address == ip, User.ip_address.like('%:%')))
    for person in candidates.yield_per(500):
        if normalised_ip(person.ip_address) == ip:
            yield person


def _forget_ip_cache():
    """Make the logins and sign-ups read the blocked addresses again; call it after each change."""
    cache.delete_memoized(banned_ip_addresses)


def add_ip_block(actor: User, raw_ip, comment: str = '', own_ip: str | None = None) -> IpBan:
    """Block one IP address for `actor`. Raises BlockRefused for anything but one address, for `own_ip` (the address the
    request comes from), for one blocked already, and when it would shut out someone `actor` may not act on."""
    ip = normalised_ip(raw_ip)
    if ip is None:
        raise BlockRefused(_('Give one address: PieFed blocks single addresses'))
    if own_ip is not None and normalised_ip(own_ip) == ip:
        raise BlockRefused(_('That is the address you are using'))
    if IpBan.query.filter_by(ip=ip).first() is not None:
        raise BlockRefused(_('That address is blocked already'))
    _refuse_if_protected(actor, (person for person in _accounts_from(ip) if person.is_local()))
    block = IpBan(ip_address=ip, notes=(comment or '').strip()[:COMMENT_MAX], source=IP_BAN_FROM_SIGN_UP_BLOCK)
    db.session.add(block)
    db.session.commit()
    _forget_ip_cache()
    add_to_modlog('add_ip_block', actor=actor, reason=block.notes or '', link_text=ip)
    return block


def _may_change(actor: User, block: IpBan) -> None:
    """Refuse (BlockRefused) an actor who may not change `block`. One the blocklists made is theirs to change; an IP
    ban a user ban made, or one whose address a banned account was seen at, needs the ban permission, everywhere, as
    the web's unban does."""
    bans = block.source != IP_BAN_FROM_SIGN_UP_BLOCK or \
        any(person.banned for person in _accounts_from(block.ip or normalised_ip(block.ip_address) or ''))
    if bans and not user_access(BAN_PERMISSION, actor.id):
        raise BlockRefused(_('A ban made this block: lifting it needs the permission to ban users'))


def update_ip_block(actor: User, block: IpBan, comment: str) -> IpBan:
    """Replace a block's note, by an actor who may change it (`_may_change`)."""
    _may_change(actor, block)
    block.notes = (comment or '').strip()[:COMMENT_MAX]
    db.session.commit()
    return block


def remove_ip_block(actor: User, block: IpBan) -> None:
    """Lift an IP block, by an actor who may change it (`_may_change`)."""
    _may_change(actor, block)
    ip = block.ip_address
    db.session.delete(block)
    db.session.commit()
    _forget_ip_cache()
    add_to_modlog('remove_ip_block', actor=actor, link_text=ip or '')


def add_email_domain_block(actor: User, raw_domain) -> EmailDomainBlock:
    """Block a domain and every domain under it. Raises BlockRefused for the actor's own domain, one blocked already,
    and one that would shut out someone `actor` may not act on."""
    domain = normalised_domain(raw_domain)
    if domain is None:
        raise BlockRefused(_('Give one domain'))
    own = split_address(actor.email or '')
    if own is not None and domain in domain_and_parents(own[1]):
        raise BlockRefused(_('Your own address is at that domain'))
    if EmailDomainBlock.query.filter_by(domain=domain).first() is not None:
        raise BlockRefused(_('That domain is blocked already'))
    _refuse_if_protected(actor, _accounts_at(domain))
    block = EmailDomainBlock(domain=domain)
    db.session.add(block)
    db.session.commit()
    _forget_email_cache()
    add_to_modlog('add_email_domain_block', actor=actor, link_text=domain)
    return block


def remove_email_domain_block(actor: User, block: EmailDomainBlock) -> None:
    """Lift an e-mail domain block."""
    domain = block.domain
    db.session.delete(block)
    db.session.commit()
    _forget_email_cache()
    add_to_modlog('remove_email_domain_block', actor=actor, link_text=domain)


def add_email_block(actor: User, email=None, digest=None) -> CanonicalEmailBlock:
    """Block one address in every spelling, under the same refusals as a domain: a block of the address `email`, or of
    the address whose canonical digest is `digest`."""
    if email:
        digest = canonical_hash(email)
        if digest is None:
            raise BlockRefused(_('Give one e-mail address'))
    elif not (isinstance(digest, str) and _HASH.fullmatch(digest.strip().lower())):
        raise BlockRefused(_('Give an e-mail address or its canonical digest'))
    digest = digest.strip().lower()
    if digest == canonical_hash(actor.email or ''):
        raise BlockRefused(_('That is your own address'))
    if CanonicalEmailBlock.query.filter_by(canonical_email_hash=digest).first() is not None:
        raise BlockRefused(_('That address is blocked already'))
    _refuse_if_protected(actor, _accounts_with_digest(digest))
    block = CanonicalEmailBlock(canonical_email_hash=digest)
    db.session.add(block)
    db.session.commit()
    _forget_email_cache()
    add_to_modlog('add_email_block', actor=actor, link_text=digest[:12])
    return block


def remove_email_block(actor: User, block: CanonicalEmailBlock) -> None:
    """Lift an e-mail address block."""
    digest = block.canonical_email_hash
    db.session.delete(block)
    db.session.commit()
    _forget_email_cache()
    add_to_modlog('remove_email_block', actor=actor, link_text=digest[:12])


def email_blocks_matching(address) -> list[CanonicalEmailBlock]:
    """The blocks that stop `address`, for an API that looks a block up by address."""
    digest = canonical_hash(address)
    return CanonicalEmailBlock.query.filter_by(canonical_email_hash=digest).all() if digest else []
