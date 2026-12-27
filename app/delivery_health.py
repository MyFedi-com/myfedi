"""Outbound delivery alert: tells the admins when other servers stop accepting what we send.

Every outbound POST adds one to an hourly Redis counter per host and status (`record_delivery`, on the Celery path;
fastapi_server writes the same keys on the piefed_notifs path). `check` moves the counters into `delivery_count`, prunes
it, and tells the admins when one kind of software, or one host that used to accept, refuses what we send.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlparse
from uuid import uuid4

from flask import current_app
from markupsafe import escape
from sqlalchemy import text

import app.extensions as app_pkg
from app.extensions import db
from app.clock import utcnow
from app.constants import NOTIF_DEFAULT
from app.email import send_email
from app.models import Instance, Notification
from app.tables.delivery import DeliveryAlert, DeliveryCount
from app.utils import recipients_for

# fastapi_server.py writes this Redis key format too
COUNTS_PREFIX = 'delivery-counts:'
ERRORS_PREFIX = 'delivery-errors:'
DRAIN_PREFIX = 'delivery-drain:'
HOUR_FORMAT = '%Y%m%d%H'
KEY_TTL_SECONDS = 3 * 24 * 3600
ANSWER_LENGTH = 200

KEEP_DAYS = 21
WINDOW_HOURS = 6
SOFTWARE_MIN_ANSWERS = 20
SOFTWARE_REFUSED_SHARE = 0.5
HOST_MIN_ANSWERS = 10
EARLIER_DAYS = 7
TOP_HOSTS = 10
SAMPLE_ANSWERS = 3
ACTIVITIES_URL = '/admin/activities?direction=out&result=failure'

ACCEPTED, REFUSED, BUSY, GONE, UNREACHABLE = 'accepted', 'refused', 'busy', 'gone', 'unreachable'

_UPSERT = text(
    'INSERT INTO delivery_count (hour, host, status, count, last_error) '
    'VALUES (:hour, :host, :status, :count, :last_error) '
    'ON CONFLICT (hour, host, status) DO UPDATE SET count = delivery_count.count + EXCLUDED.count, '
    'last_error = COALESCE(EXCLUDED.last_error, delivery_count.last_error)')


def status_class(status: str) -> str:
    """accepted (2xx), gone (410, 418), busy (429, 5xx), refused (any other answer), unreachable (no answer)."""
    try:
        code = int(status)
    except (TypeError, ValueError):
        return UNREACHABLE
    if 200 <= code < 300:
        return ACCEPTED
    if code in (410, 418):
        return GONE
    if code == 429 or code >= 500:
        return BUSY
    return REFUSED


def record_delivery(uri: str, status: str, answer: str | None = None) -> None:
    """Count one outbound POST to `uri` that got `status` (an HTTP code, 'timeout' or 'error'), keeping `answer` when
    it was not accepted. Best effort: never raises."""
    try:
        host = urlparse(uri).hostname
        if not host:
            return
        hour = utcnow().strftime(HOUR_FORMAT)
        entry = f'{host} {status}'
        pipe = app_pkg.redis_client.pipeline(transaction=False)
        pipe.hincrby(COUNTS_PREFIX + hour, entry, 1)
        pipe.expire(COUNTS_PREFIX + hour, KEY_TTL_SECONDS)
        if answer and status_class(status) != ACCEPTED:
            pipe.hset(ERRORS_PREFIX + hour, entry, answer[:ANSWER_LENGTH])
            pipe.expire(ERRORS_PREFIX + hour, KEY_TTL_SECONDS)
        pipe.execute()
    except Exception:
        pass   # counting must never fail or slow a delivery


def _take(prefix: str) -> dict[tuple[datetime, str], dict[str, str]]:
    """Every `prefix` hash, removed from Redis: {(hour, key's own name): {entry: value}}. Each key is renamed before
    it is read, so an increment arriving meanwhile starts a new key, drained next time."""
    redis = app_pkg.redis_client
    taken = {}
    for key in list(redis.scan_iter(match=prefix + '*')):
        try:
            hour = datetime.strptime(key[len(prefix):], HOUR_FORMAT)
        except ValueError:
            continue
        holding = f'{DRAIN_PREFIX}{uuid4().hex}'
        if not redis.renamenx(key, holding):
            continue
        redis.expire(holding, KEY_TTL_SECONDS)
        taken[(hour, key)] = redis.hgetall(holding)
        redis.delete(holding)
    return taken


def drain() -> int:
    """Move the Redis counters into delivery_count; the number of rows written."""
    rows: dict[tuple[datetime, str, str], dict] = {}

    def row(hour, entry):
        """The row being built for this hour and entry, or None for an entry that is not "host status"."""
        host, _, status = entry.rpartition(' ')
        if not host or not status:
            return None
        return rows.setdefault((hour, host, status), {'hour': hour, 'host': host[:256], 'status': status[:16],
                                                      'count': 0, 'last_error': None})

    for (hour, _key), entries in _take(COUNTS_PREFIX).items():
        for entry, value in entries.items():
            target = row(hour, entry)
            if target is not None:
                try:
                    target['count'] += int(value)
                except ValueError:
                    continue
    for (hour, _key), entries in _take(ERRORS_PREFIX).items():
        for entry, value in entries.items():
            target = row(hour, entry)
            if target is not None:
                target['last_error'] = value[:256]
    if rows:
        db.session.execute(_UPSERT, list(rows.values()))
        db.session.commit()
    return len(rows)


def prune(now: datetime) -> int:
    """Delete the counts older than KEEP_DAYS; the number deleted. The earlier days are what `findings` compares with.
    """
    deleted = db.session.query(DeliveryCount).filter(DeliveryCount.hour < now - timedelta(days=KEEP_DAYS)).delete()
    db.session.commit()
    return deleted


@dataclass
class Tally:
    """One software's or one host's deliveries in the window. `refusals` counts by status, `refused_hosts` by host, and
    `answers` keeps the last answer by (status, host).
    """
    classes: Counter = field(default_factory=Counter)
    refusals: Counter = field(default_factory=Counter)
    refused_hosts: Counter = field(default_factory=Counter)
    answers: dict = field(default_factory=dict)

    @property
    def answered(self) -> int:
        """How many deliveries got a verdict: accepted or refused. Busy, gone and unreachable say nothing of whether
        what we send is acceptable.
        """
        return self.classes[ACCEPTED] + self.classes[REFUSED]

    @property
    def refused(self) -> int:
        """How many deliveries were refused."""
        return self.classes[REFUSED]

    def add(self, host: str, status: str, count: int, last_error: str | None) -> None:
        """Count one row of `delivery_count` into this tally."""
        kind = status_class(status)
        self.classes[kind] += count
        if kind == REFUSED:
            self.refusals[status] += count
            self.refused_hosts[host] += count
            if last_error:
                self.answers[(status, host)] = last_error


def window_start(now: datetime) -> datetime:
    """The first hour the window covers; the current, unfinished hour is its last."""
    return now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=WINDOW_HOURS - 1)


def tallies(now: datetime) -> tuple[dict[str, Tally], dict[str, Tally]]:
    """The window's deliveries per software (Instance.software, lowercased) and per host."""
    by_software: dict[str, Tally] = defaultdict(Tally)
    by_host: dict[str, Tally] = defaultdict(Tally)
    rows = db.session.query(DeliveryCount.host, DeliveryCount.status, DeliveryCount.count,
                            DeliveryCount.last_error).filter(DeliveryCount.hour >= window_start(now)).all()
    hosts = {host for host, _status, _count, _error in rows}
    software = {domain: (name or '').lower() for domain, name in
                db.session.query(Instance.domain, Instance.software).filter(Instance.domain.in_(hosts))} \
        if hosts else {}
    for host, status, count, last_error in rows:
        by_host[host].add(host, status, count, last_error)
        if software.get(host):
            by_software[software[host]].add(host, status, count, last_error)
    return by_software, by_host


def _accepted_earlier(hosts: list[str], now: datetime) -> set[str]:
    """Those of `hosts` that accepted something in the days before the window: only for them is refusing everything a
    change.
    """
    if not hosts:
        return set()
    start = window_start(now)
    return {host for (host,) in db.session.query(DeliveryCount.host).filter(
        DeliveryCount.host.in_(hosts), DeliveryCount.hour >= start - timedelta(days=EARLIER_DAYS),
        DeliveryCount.hour < start, DeliveryCount.status.like('2%'), DeliveryCount.count > 0).distinct()}


def findings(now: datetime) -> dict[str, tuple[str, Tally]]:
    """{scope: (label, tally)} for every rule that holds now: a kind of software most of whose servers refuse us, and a
    host that used to accept and now refuses everything. A host is left out when its software is already reported.
    """
    by_software, by_host = tallies(now)
    found = {}
    for name, tally in by_software.items():
        if tally.answered >= SOFTWARE_MIN_ANSWERS and tally.refused >= SOFTWARE_REFUSED_SHARE * tally.answered:
            found[f'software:{name}'] = (f'{name} servers', tally)
    alerted_software = {scope.split(':', 1)[1] for scope in found}
    software_of = dict(db.session.query(Instance.domain, Instance.software).filter(
        Instance.domain.in_(list(by_host)))) if by_host else {}
    candidates = [host for host, tally in by_host.items()
                  if tally.answered >= HOST_MIN_ANSWERS and tally.refused == tally.answered
                  and (software_of.get(host) or '').lower() not in alerted_software]
    for host in sorted(_accepted_earlier(candidates, now)):
        found[f'host:{host}'] = (host, by_host[host])
    return found


def describe(label: str, tally: Tally) -> str:
    """One finding as text for the alert: its refusals by status and host, with sample answers."""
    share = round(100 * tally.refused / tally.answered) if tally.answered else 0
    lines = [f'{label}: {tally.refused} of {tally.answered} answers in the last {WINDOW_HOURS} h were refusals '
             f'({share}%).',
             '  Refusals by status: ' + ', '.join(f'{status} x{count}' for status, count
                                                   in tally.refusals.most_common()),
             '  Hosts: ' + ', '.join(f'{host} ({count})' for host, count in tally.refused_hosts.most_common(TOP_HOSTS))]
    samples = sorted(tally.answers.items(), key=lambda item: -tally.refused_hosts[item[0][1]])[:SAMPLE_ANSWERS]
    if samples:
        lines.append('  What they answered:')
        lines += [f'    {status} from {host}: {answer}' for (status, host), answer in samples]
    others = {kind: tally.classes[kind] for kind in (BUSY, UNREACHABLE, GONE) if tally.classes[kind]}
    if others:
        lines.append('  Also: ' + ', '.join(f'{kind} {count}' for kind, count in others.items()))
    return '\n'.join(lines)


def _title(text_: str) -> str:
    """`text_` cut to fit a notification's title."""
    return text_ if len(text_) <= 150 else text_[:149] + '…'


def _notify(title: str, body: str) -> None:
    """Tell every admin, by a notification each and one mail to ERRORS_TO when that is set."""
    # author_id is the recipient: the API's schema requires an author, and no one caused it
    for admin in recipients_for('change instance settings'):
        db.session.add(Notification(title=_title(title), url=ACTIVITIES_URL, user_id=admin.id, author_id=admin.id,
                                    notif_type=NOTIF_DEFAULT, subtype='delivery_alert', targets={'gen': '0'}))
        admin.unread_notifications += 1
    db.session.commit()
    errors_to = [address.strip() for address in (current_app.config.get('ERRORS_TO') or '').split(',')
                 if address.strip()]
    if errors_to:
        send_email(title, current_app.config['MAIL_FROM'], errors_to, body, f'<pre>{escape(body)}</pre>')


def _alert_title(opened: list[tuple[str, Tally]]) -> str:
    """The title of an alert: the first finding, and how many more there are."""
    label, tally = opened[0]
    first = f'{label} refused {tally.refused} of {tally.answered} deliveries in {WINDOW_HOURS} h'
    more = f' (and {len(opened) - 1} more)' if len(opened) > 1 else ''
    return f'Outbound federation: {first}{more}'


def check(now: datetime | None = None) -> tuple[list[str], list[str]]:
    """Drain, prune, and open or close alert episodes; tell the admins once per change. (opened, closed) scopes."""
    now = now or utcnow()
    drain()
    prune(now)
    found = findings(now)
    open_alerts = {alert.scope: alert for alert in DeliveryAlert.query.filter(DeliveryAlert.closed_at.is_(None))}
    opened = [scope for scope in sorted(found) if scope not in open_alerts]
    closed = [scope for scope in sorted(open_alerts) if scope not in found]
    for scope in opened:
        db.session.add(DeliveryAlert(scope=scope, opened_at=now, detail=describe(*found[scope])))
    for scope in closed:
        open_alerts[scope].closed_at = now
    db.session.commit()
    if opened:
        body = '\n\n'.join(describe(*found[scope]) for scope in opened)
        _notify(_alert_title([found[scope] for scope in opened]),
                f'{body}\n\nEach failed delivery is listed under Admin -> Activities ({ACTIVITIES_URL}). Once the '
                f'cause is fixed, what was refused can be sent again: flask resend-outage --help.')
    if closed:
        labels = ', '.join(scope.split(':', 1)[1] + (' servers' if scope.startswith('software:') else '')
                           for scope in closed)
        _notify(f'Outbound federation: {labels} accept deliveries again',
                f'No longer refusing most deliveries over the last {WINDOW_HOURS} h: {labels}.')
    return opened, closed


def report(now: datetime | None = None) -> str:
    """The window's counts per software and the most-refused hosts, for a person looking into an outage."""
    now = now or utcnow()
    by_software, by_host = tallies(now)
    lines = [f'Outbound deliveries since {window_start(now):%Y-%m-%d %H:00} UTC',
             f'{"software":<20} {"accepted":>9} {"refused":>8} {"busy":>6} {"unreach":>8} {"gone":>6}']
    for name, tally in sorted(by_software.items(), key=lambda item: -item[1].refused):
        lines.append(f'{name:<20} {tally.classes[ACCEPTED]:>9} {tally.classes[REFUSED]:>8} {tally.classes[BUSY]:>6} '
                     f'{tally.classes[UNREACHABLE]:>8} {tally.classes[GONE]:>6}')
    refusing = sorted(((host, tally) for host, tally in by_host.items() if tally.refused),
                      key=lambda item: -item[1].refused)[:TOP_HOSTS]
    if refusing:
        lines.append('Most refusals:')
        lines += [f'  {host}: {tally.refused} of {tally.answered} '
                  f'({", ".join(f"{s} x{c}" for s, c in tally.refusals.most_common(3))})' for host, tally in refusing]
    return '\n'.join(lines)
