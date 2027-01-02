"""Whether each hosted domain works: does its DNS point here, may it have a certificate, does it answer over HTTPS
(docs/superpowers/specs/2027-01-01-hosted-domain-check-design.md, whose rules are DC1 to DC10).

`flask send-queue` queues `check_domains_task` every minute, where SITE_ADDRESSES says what a domain must point to. The
looking is done in threads that touch no database (`look`), and what was found is then stored one domain at a time
(`_store`), with the notices it gives rise to. app.domain_status puts the record into words.
"""
import ssl
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import NamedTuple

import certifi
import httpx
from flask import current_app
from flask_babel import _, force_locale
from redis.exceptions import LockError
from sqlalchemy import select

import app.extensions as app_pkg
from app.constants import NOTIF_DEFAULT
from app.dns_lookup import Lookup
from app.domain_status import (ADDRESS, CAA, CERTIFICATE, CHALLENGE, CODE, IPV6, NO_ADDRESS, NO_ANSWER, SERVERS, SITE,
                               problem_of)
from app.email import send_site_works_email
from app.extensions import celery, db
from app.models import Notification, SiteDomain, User, utcnow
from app.member_site_states import advance_site
from app.pinned_http import fetch_deadline, operator_transport
from app.storefront import clear_domain_cache, is_local_server_name, normalise_host
from app.tables.domain_check import DomainCheck
from app.tables.member_sites import ACTIVE, MemberSite
from app.utils import get_recipient_language, get_task_session, patch_db_session, recipients_for

DNS_SECONDS = 20
VISIT_SECONDS = 60   # the web server fetches the certificate while the first visitor waits
AT_ONCE = 8
LOCK_SECONDS = 600
VISIT_AGAIN = timedelta(minutes=15)   # 4 an hour, where the authority allows 5 failures
STAFF_WAIT = timedelta(minutes=20)

RIGHT, WRONG, CHANGING, UNKNOWN = 'right', 'wrong', 'changing', 'unknown'


class Verdict(NamedTuple):
    """What one question came to, and for anything but RIGHT the problem, the name it is with and the address seen."""
    state: str
    problem: str | None = None
    name: str | None = None
    detail: str | None = None


class Subject(NamedTuple):
    """A domain to look at, as it was when the check began. `visits` is whether to visit it once its DNS is right."""
    id: int
    domain: str
    code: str | None
    works: bool
    visits: bool


class Wants(NamedTuple):
    """What every domain is held to, from the configuration, and `visit_at`, where this site's web server answers."""
    addresses: frozenset[str]
    authorities: frozenset[str]
    visit_at: str


class Found(NamedTuple):
    """What a look at a domain came to. `caa` is not asked once the domain works, `code` only where there is one, and
    `visit` is None when it was not visited."""
    www: bool | None
    addresses: Verdict
    code: Verdict | None
    caa: Verdict | None
    visit: Verdict | None

    def worst(self) -> Verdict:
        """The first thing that is wrong, else the first that is not known to be right, else RIGHT."""
        asked = [verdict for verdict in (self.addresses, self.code, self.caa, self.visit) if verdict is not None]
        return _worst(asked)


def _worst(verdicts: list[Verdict]) -> Verdict:
    """WRONG before UNKNOWN before CHANGING before RIGHT, the earlier of two alike."""
    return min(verdicts, key=lambda verdict: (WRONG, UNKNOWN, CHANGING, RIGHT).index(verdict.state))


def _judge(name: str, answers: list[frozenset[str]], wrong) -> Verdict:
    """What all of a zone's servers together say of `name`. `wrong(answer)` is None for a right one, else the problem
    and its detail."""
    if not answers:
        return Verdict(UNKNOWN, NO_ANSWER, name)
    problems = [found for found in map(wrong, answers) if found is not None]
    if not problems:
        return Verdict(RIGHT)
    if len(problems) < len(answers):
        return Verdict(CHANGING, SERVERS, name)
    return Verdict(WRONG, problems[0][0], name, problems[0][1])


def check_addresses(lookup: Lookup, name: str, ours: frozenset[str]) -> Verdict:
    """DC2: the name has an address of ours, and no other."""
    def wrong(seen):
        others = sorted(seen - ours, key=lambda address: (':' in address, address))
        if not seen:
            return NO_ADDRESS, None
        if not others:
            return None
        return (IPV6 if ':' in others[0] else ADDRESS), others[0]
    return _judge(name, lookup.ask(name, 'A', 'AAAA'), wrong)


def check_caa(lookup: Lookup, name: str, authorities: frozenset[str]) -> Verdict:
    """DC3: the CAA records nearest above the name allow one of `authorities` to issue for it (RFC 8659)."""
    def wrong(records):
        issuers = [value.split(';')[0].strip().lower() for tag, _space, value in
                   (record.partition(' ') for record in records) if tag.lower() == 'issue']
        return None if not issuers or authorities.intersection(issuers) else (CAA, None)
    labels = name.split('.')
    for start in range(len(labels)):
        at = '.'.join(labels[start:])
        answers = lookup.ask(at, 'CAA')
        if not answers or any(answers):
            return _judge(at, answers, wrong)
    return Verdict(RIGHT)


def check_code(lookup: Lookup, domain: str, code: str) -> Verdict:
    """DC4: the member's code is in a TXT record at its own name under the domain."""
    name = f'{CHALLENGE}.{domain}'
    return _judge(name, lookup.ask(name, 'TXT'),
                  lambda texts: None if code in {text.strip() for text in texts} else (CODE, None))


def _tls() -> ssl.SSLContext:
    """What a visitor's browser does: a certificate for the name, from an authority it knows."""
    return ssl.create_default_context(cafile=certifi.where())


def _no_certificate(error: BaseException) -> bool:
    """Whether a visit failed for want of a certificate: TLS refused it, or the connection was still being made when the
    time ran out, which is where the web server waits for one."""
    if isinstance(error, httpx.ConnectTimeout):
        return True
    while error is not None:
        if isinstance(error, ssl.SSLError):
            return True
        error = error.__cause__ or error.__context__
    return False


def visit_address(config) -> str:
    """Where visits connect, whatever a domain's own DNS says by then: the operator's SITE_HTTPS_ADDRESS, for a container
    that cannot reach its host's public address, else the first of SITE_ADDRESSES."""
    first = config['SITE_ADDRESSES'][0]
    return config['SITE_HTTPS_ADDRESS'] or (f'[{first}]' if first.version == 6 else str(first))


def visit(name: str, visit_at: str) -> Verdict:
    """DC6: `name` answers over HTTPS with a certificate of its own, when asked for at `visit_at`. Only the status is read,
    and all of it may take VISIT_SECONDS."""
    try:
        with fetch_deadline(VISIT_SECONDS), \
                httpx.Client(transport=operator_transport(verify=_tls()), timeout=VISIT_SECONDS) as client, \
                client.stream('GET', f'https://{visit_at}/health', headers={'Host': name},
                              extensions={'sni_hostname': name}) as answer:
            status = answer.status_code
    except httpx.HTTPError as error:
        return Verdict(WRONG, CERTIFICATE if _no_certificate(error) else SITE, name)
    return Verdict(RIGHT) if status == 200 else Verdict(WRONG, SITE, name)


def look(subject: Subject, wants: Wants) -> Found:
    """Everything there is to find out about a domain now. Touches no database, so it may run in any thread."""
    lookup = Lookup(DNS_SECONDS)
    names = [subject.domain]
    addresses = check_addresses(lookup, subject.domain, wants.addresses)
    www = lookup.is_apex(subject.domain)
    if www:
        names.append(f'www.{subject.domain}')
        addresses = _worst([addresses, check_addresses(lookup, names[1], wants.addresses)])
    code = check_code(lookup, subject.domain, subject.code) if subject.code else None
    caa = None if subject.works else _worst([check_caa(lookup, name, wants.authorities) for name in names])
    found = Found(www, addresses, code, caa, None)
    if subject.visits and found.worst().state == RIGHT:
        found = found._replace(visit=_worst([visit(name, wants.visit_at) for name in names]))
    return found


def _since(now_so: bool, since: datetime | None, now: datetime) -> datetime | None:
    """When something began, if it is so now."""
    return (since or now) if now_so else None


def _apply(row: DomainCheck, found: Found, now: datetime) -> None:
    """Store what a look found."""
    worst = found.worst()
    row.checked_at = now
    if found.www is not None:
        row.www = found.www
    row.unknown_since = _since(UNKNOWN in (found.addresses.state, found.code and found.code.state), row.unknown_since,
                               now)
    if found.code is not None and found.code.state == RIGHT:
        row.proved_at = row.proved_at or now
    if row.worked_at is not None:
        if found.addresses.state in (RIGHT, WRONG):
            row.lost_since = _since(found.addresses.state == WRONG, row.lost_since, now)
        if row.proved_at is not None and found.code is not None and found.code.state in (RIGHT, WRONG):
            row.code_missing_since = _since(found.code.state == WRONG, row.code_missing_since, now)
    elif worst.state == RIGHT or found.visit is not None:
        row.dns_right_at = row.dns_right_at or now
        if row.code is not None:
            row.started_at = row.started_at or now
        if found.visit is None:
            if row.problem != CERTIFICATE:   # DC5 has only now let it have one, or the next visit has to wait
                row.problem, row.problem_name, row.detail = CERTIFICATE, None, None
            return
        if found.visit.state == RIGHT:
            row.worked_at = now
        elif found.visit.problem == CERTIFICATE:
            row.uncertified_at = now
    row.problem, row.problem_name, row.detail = worst.problem, worst.name, worst.detail


def _notify(user: User, title: str, url: str, subtype: str, site_domain_id: int) -> None:
    """One notification, in the caller's transaction."""
    db.session.add(Notification(title=title[:150], url=url, user_id=user.id, author_id=user.id,
                                notif_type=NOTIF_DEFAULT, subtype=subtype,
                                targets={'gen': '0', 'site_domain_id': site_domain_id}))
    user.unread_notifications = (user.unread_notifications or 0) + 1


def _store(subject: Subject, found: Found, now: datetime) -> None:
    """Store what was found about one domain and tell those it concerns, in one transaction, then send the owner's
    email, and give one who has just shown that the name is theirs their role. Nothing is stored for a domain deleted, or given to another member, while it was looked at."""
    domain = db.session.query(SiteDomain.id).filter_by(id=subject.id).with_for_update(read=True).first()
    row = DomainCheck.query.filter_by(site_domain_id=subject.id).with_for_update().populate_existing().first()
    if domain is None or (row.code if row is not None else None) != subject.code:
        db.session.rollback()
        return
    if row is None:
        row = DomainCheck(site_domain_id=subject.id)
        db.session.add(row)
    allowed, proved, ready = row.dns_right_at, row.proved, row.ready
    _apply(row, found, now)
    if row.problem is not None and row.problem_name is None:
        row.problem_name = subject.domain
    site = MemberSite.query.filter_by(site_domain_id=subject.id, state=ACTIVE).first()
    owner = db.session.get(User, site.owner_id) if site is not None and site.owner_id is not None else None
    works_now = row.ready and not ready and owner is not None
    if works_now:
        with force_locale(get_recipient_language(owner.id)):
            _notify(owner, _('%(domain)s works now.', domain=subject.domain), f'/admin/site?domain={subject.id}',
                    'domain_works', subject.id)
    elif owner is not None and row.worked_at is None and row.staff_told_at is None and row.started_at is not None \
            and now - row.started_at >= STAFF_WAIT:
        row.staff_told_at = now
        for staff in recipients_for('manage domains'):
            with force_locale(get_recipient_language(staff.id)):
                _notify(staff, _('%(domain)s does not work yet.', domain=subject.domain) + ' ' + (problem_of(row) or ''),
                        '/admin/domains', 'domain_waiting', subject.id)
    opened = allowed is None and row.dns_right_at is not None
    runs_now = site.id if site is not None and row.proved and not proved else None
    db.session.commit()
    if opened:
        clear_domain_cache()   # it holds which domains may have a certificate
    if works_now and owner.email:
        try:
            with force_locale(get_recipient_language(owner.id)):
                send_site_works_email(owner, subject.domain)
        except Exception as error:
            current_app.logger.error(f'domain {subject.id}: no mail for account {owner.id}: {type(error).__name__}')
    if runs_now is not None:
        advance_site(runs_now)


def _subjects(now: datetime) -> list[Subject]:
    """Every domain to look at: those served over HTTPS to everybody."""
    rows = db.session.execute(
        select(SiteDomain.id, SiteDomain.domain, DomainCheck.code, DomainCheck.worked_at, DomainCheck.dns_right_at,
               DomainCheck.uncertified_at)
        .outerjoin(DomainCheck, DomainCheck.site_domain_id == SiteDomain.id)
        .where(SiteDomain.scheme == 'https', SiteDomain.is_onion.is_(False)).order_by(SiteDomain.id)).all()
    return [Subject(row.id, normalise_host(row.domain), row.code, row.worked_at is not None,
                    row.worked_at is None and row.dns_right_at is not None
                    and (row.uncertified_at is None or now - row.uncertified_at >= VISIT_AGAIN))
            for row in rows if not is_local_server_name(row.domain)]


def check_domains() -> int:
    """Look at every hosted domain and store what was found; how many were stored. One domain's failure is logged, and
    leaves the others to go ahead."""
    config = current_app.config
    wants = Wants(frozenset(map(str, config['SITE_ADDRESSES'])), frozenset(config['CERTIFICATE_AUTHORITIES']),
                  visit_address(config))
    subjects = _subjects(utcnow())
    db.session.rollback()   # no transaction stays open while strangers' servers are waited for
    stored = 0
    with ThreadPoolExecutor(AT_ONCE) as pool:
        looks = {pool.submit(look, subject, wants): subject for subject in subjects}
        for done in as_completed(looks):
            try:
                _store(looks[done], done.result(), utcnow())
                stored += 1
            except Exception as error:
                db.session.rollback()
                current_app.logger.error(f'domain {looks[done].id} not checked: {type(error).__name__}')
    return stored


@celery.task
def check_domains_task() -> None:
    """`check_domains`, unless another worker is at it."""
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session), \
                    app_pkg.redis_client.lock('lock:domain-check', timeout=LOCK_SECONDS, blocking=False):
                check_domains()
        except LockError:
            current_app.logger.info('domains not checked: the last check is still running')
        finally:
            session.close()


def queue_domain_check() -> None:
    """Queue a check of every hosted domain, where SITE_ADDRESSES is set. One not begun within a minute is dropped: the
    next has been queued by then."""
    if current_app.config['SITE_ADDRESSES']:
        check_domains_task.apply_async(expires=60)
