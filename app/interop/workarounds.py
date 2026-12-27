"""Named, versioned workarounds for peer software.

Matchers dispatch on object shape, never on `software` or host. Only this registry may read `Instance.software` and
`version`; each entry records what it covers, why it exists and when it was observed, so it can be retired.
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from flask import current_app

from app.extensions import cache, db
from app.tables.discovery import DiscoveryEntry
from app.utils import remote_instance_software

UNKNOWN_SOFTWARE = ('', 'unknown')   # find_instance_id creates a row with software='unknown' until nodeinfo is read
NODEINFO_TIMEOUT = 5                 # seconds for the whole read, as it runs on the inbox path
FAILED_READ_TTL = 24 * 60 * 60       # seconds before a host whose nodeinfo failed is asked again
# Directories that list one platform's servers only (SepiaSearch: PeerTube; index.castopod.org: Castopod), so a host
# they list runs that software. Read when nodeinfo cannot be: many Castopod servers answer neither nodeinfo nor
# NodeInfo2, and their podcasts would never get a community
DIRECTORY_SOFTWARE = ('castopod', 'peertube')


@dataclass(frozen=True)
class Workaround:
    """One peer behaviour this server allows for: an entry of WORKAROUNDS, which a matcher here looks up by `name`."""
    name: str
    software: str               # Instance.software, lowercased
    versions: tuple[str, str]   # the oldest and newest versions observed to need it
    reason: str
    observed: str               # ISO date the behaviour was verified


WORKAROUNDS = {w.name: w for w in (
    Workaround(name='castopod_person_is_podcast', software='castopod', versions=('1.13.4', '1.15.5'),
               reason="Castopod publishes a podcast's actor as type Person, not Podcast, and federates only "
                      "podcasts: every actor on a Castopod server is a podcast (interop D24). Six servers checked.",
               observed='2026-10-04'),
)}


def _host(url) -> str:
    """The lowercased host of a url, or '' when it has none or cannot be parsed."""
    try:
        return (urlsplit(url).hostname or '').lower() if isinstance(url, str) else ''
    except ValueError:
        return ''


def instance_software(instance) -> str:
    """`instance.software`, lowercased. Unknown software is read once from the host's nodeinfo (capped at
    NODEINFO_TIMEOUT) and stored on the row; an offline instance, or nodeinfo that cannot be read, stays unknown ('')
    unless a directory lists it. A failed or unknown read is remembered per domain for FAILED_READ_TTL, so a host whose
    nodeinfo is slow, broken or missing costs one request a day rather than one per actor."""
    software = (instance.software or '').strip().lower()
    if software not in UNKNOWN_SOFTWARE:
        return software
    if not instance.online() or not instance.domain:
        return ''
    failed_key = f'interop:nodeinfo-failed:{instance.domain.strip().lower()}'
    if cache.get(failed_key):
        return _software_from_directory(instance)
    try:
        software = remote_instance_software(f'https://{instance.domain}', timeout=NODEINFO_TIMEOUT)
    except Exception as ex:   # transport, status or shape: the software stays unknown
        current_app.logger.info(f'nodeinfo for {instance.domain} unreadable: {ex}')
        software = ''
    if software in UNKNOWN_SOFTWARE:
        cache.set(failed_key, True, timeout=FAILED_READ_TTL)
        return _software_from_directory(instance)
    instance.software = software[:50]
    db.session.commit()
    return instance.software


def is_castopod_podcast(actor_json, instance) -> bool:
    """True when an actor document is a Castopod podcast: type `Podcast`, or (workaround castopod_person_is_podcast)
    type `Person` whose id is on `instance`, the actor's own host, and that instance runs Castopod."""
    if not isinstance(actor_json, dict):
        return False
    kind = actor_json.get('type')
    if kind == 'Podcast':
        return True
    if kind != 'Person' or instance is None:
        return False
    actor_host = _host(actor_json.get('id'))
    if not actor_host or actor_host != (instance.domain or '').strip().lower():
        return False
    return instance_software(instance) == WORKAROUNDS['castopod_person_is_podcast'].software


def _software_from_directory(instance) -> str:
    """The platform a single-platform directory lists `instance`'s host under; '' when none does. Never stored: it is
    third-party data, so the row stays unknown and nodeinfo is asked again once the failure expires, and wins. A wrong
    or hostile listing must not misclassify a host for good."""
    domain = instance.domain.strip().lower()
    row = db.session.query(DiscoveryEntry.platform).filter(db.func.lower(DiscoveryEntry.host) == domain,
                                                           DiscoveryEntry.platform.in_(DIRECTORY_SOFTWARE)).first()
    return row.platform if row is not None else ''
