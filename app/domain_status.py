"""What is wrong with a hosted domain, in words, for the admin's Domains page, its owner's page and the notices.

app.domain_check finds it out and stores it (app.tables.domain_check).
"""
from typing import NamedTuple

from flask import current_app
from flask_babel import _

from app.models import SiteDomain, User
from app.tables.domain_check import DomainCheck
from app.tables.member_sites import FROZEN, MemberSite

NO_ADDRESS, ADDRESS, IPV6, CAA, CODE, SERVERS, CERTIFICATE, SITE, NO_ANSWER = (
    'no_address', 'address', 'ipv6', 'caa', 'code', 'servers', 'certificate', 'site', 'no_answer')
CHALLENGE = '_piefed-challenge'


def problem_text(problem: str, name: str, detail: str | None) -> str:
    """One problem in words. `detail` is an address as `ipaddress` writes it, never what a stranger's server sent."""
    if problem == NO_ADDRESS:
        return _('%(name)s has no address yet.', name=name)
    if problem == ADDRESS:
        return _('%(name)s points to %(address)s.', name=name, address=detail)
    if problem == IPV6:
        return _('%(name)s has an IPv6 address that is not this site\'s, %(address)s: remove that AAAA record.',
                 name=name, address=detail)
    if problem == CAA:
        return _('A CAA record of %(name)s does not allow %(authorities)s.', name=name,
                 authorities=', '.join(current_app.config['CERTIFICATE_AUTHORITIES']))
    if problem == CODE:
        return _('The TXT record with the code is missing at %(name)s.', name=name)
    if problem == SERVERS:
        return _('The name servers of %(name)s do not agree yet: a change is on its way to all of them.', name=name)
    if problem == CERTIFICATE:
        return _('The certificate of %(name)s is not ready.', name=name)
    if problem == SITE:
        return _('%(name)s did not answer as it should over HTTPS.', name=name)
    return _('The name servers of %(name)s did not answer.', name=name)


def problem_of(row: DomainCheck) -> str | None:
    """What is wrong with the domain now, in words, or None."""
    return problem_text(row.problem, row.problem_name, row.detail) if row.problem else None


class Status(NamedTuple):
    """A domain's state as the Domains page shows it: a word or two, what is wrong, and when it was last looked at."""
    word: str
    problem: str | None
    checked: str | None


def _word(row: DomainCheck) -> str:
    if row.lost_since is not None:
        return _('Lost since %(time)s', time=row.lost_since.strftime('%Y-%m-%d %H:%M'))
    if row.unknown_since is not None:
        return _('Unknown')
    return _('Works') if row.worked_at is not None else _('Waiting')


def statuses() -> dict[int, Status] | None:
    """Each checked domain's state, by its id; None where domains are not checked. One query."""
    if not current_app.config['SITE_ADDRESSES']:
        return None
    return {row.site_domain_id: Status(_word(row), problem_of(row), row.checked_at.strftime('%Y-%m-%d %H:%M'))
            for row in DomainCheck.query.filter(DomainCheck.checked_at.is_not(None))}


class Record(NamedTuple):
    """A DNS record that the member is to set."""
    name: str
    kind: str
    value: str


class Setup(NamedTuple):
    """How far a member's own domain is, for their Subscription page. `records` are those to set, for a name they brought
    that does not work yet or is not shown to be theirs; `keep` is the TXT record that must stay for as long as they run the site."""
    domain: str
    works: bool
    own_name: bool
    records: list[Record]
    keep: Record | None
    problem: str | None


def own_setup(user: User) -> Setup | None:
    """How far the domain `user` runs is: None without one, while it is frozen, and where domains are not checked."""
    site = MemberSite.query.filter_by(owner_id=user.id).first()
    if site is None or site.state == FROZEN or not current_app.config['SITE_ADDRESSES']:
        return None
    row = DomainCheck.query.filter_by(site_domain_id=site.site_domain_id).first()
    if row is None:
        return None
    domain = SiteDomain.query.filter_by(id=site.site_domain_id).one().domain
    works = row.ready
    code = Record(f'{CHALLENGE}.{domain}', 'TXT', row.code) if row.code else None
    records = []
    if code is not None and not works:
        names = [domain, f'www.{domain}'] if row.www else [domain]
        records = [Record(name, 'A' if address.version == 4 else 'AAAA', str(address))
                   for name in names for address in current_app.config['SITE_ADDRESSES']] + [code]
    return Setup(domain, works, code is not None, records, code, problem_of(row))
