"""The daily discovery refresh (interop D24): `flask refresh_discovery`, from daily.sh. Never on a request."""
from datetime import timedelta
from urllib.parse import urlparse

from flask import current_app
from sqlalchemy.dialects.postgresql import insert

from app.extensions import db
from app.community.util import is_bad_name
from app.discovery import KIND_COMMUNITY, KIND_PERSON, PLATFORMS, castopod, mastodon, peertube, pixelfed, sources
from app.discovery.filters import URL_LIMIT, banned_domain_names, clean_https_url, clean_name, host_is_excluded, \
    looks_nsfw, peertube_isolated_hosts
from app.discovery.timing import timed
from app.models import utcnow
from app.tables.discovery import DiscoveryEntry

EXPIRY_DAYS = 30
MAX_PER_HOST = 20
MAX_PER_SOURCE = 500
# index.castopod.org lists about 1900 podcasts, and the whole index is kept
SOURCE_LIMITS = {castopod.SOURCE: 2500}
# Big Castopod hosts list 60-90 podcasts each (owner's ruling 2026-10-05); every other source keeps MAX_PER_HOST
HOST_LIMITS = {castopod.SOURCE: 100}
HOST_LIMIT = 255  # DiscoveryEntry.host is String(255)

FETCHERS = {
    peertube.SOURCE: peertube.fetch_peertube_channels,
    castopod.SOURCE: castopod.fetch_castopod_podcasts,
    mastodon.SOURCE: mastodon.fetch_mastodon_people,
    pixelfed.CURATED_SOURCE: pixelfed.fetch_pixelfed_org_people,   # before fedidb, which leaves its hosts out
    pixelfed.SOURCE: pixelfed.fetch_pixelfed_people,
}

_UPDATED = ('kind', 'platform', 'name', 'host', 'avatar_url', 'followers', 'nsfw', 'source', 'last_seen')


def _utf8_length(value: str) -> int:
    # surrogatepass: a lone surrogate from a peer's JSON is measured here rather than raising
    return len(value.encode('utf-8', 'surrogatepass'))


def source_limit(source: str) -> int:
    return SOURCE_LIMITS.get(source, MAX_PER_SOURCE)


def host_limit(source: str) -> int:
    return HOST_LIMITS.get(source, MAX_PER_HOST)


def clean_entries(entries, exclude, limit: int | None = None, per_host_limit: int | None = None) -> list[dict]:
    """Validated, filtered, de-duplicated and capped copies of one source's entries, in source order. At most
    `limit` are kept (MAX_PER_SOURCE when it is not given), and at most `per_host_limit` from one host
    (MAX_PER_HOST when it is not given)."""
    limit = MAX_PER_SOURCE if limit is None else limit
    per_host_limit = MAX_PER_HOST if per_host_limit is None else per_host_limit
    kept, per_host, seen = [], {}, set()
    for entry in entries:
        if len(kept) >= limit:
            break
        if not isinstance(entry, dict) or entry.get('kind') not in (KIND_COMMUNITY, KIND_PERSON) \
                or entry.get('platform') not in PLATFORMS:
            continue
        if isinstance(entry.get('actor_url'), str) and _utf8_length(entry['actor_url']) > URL_LIMIT:
            # DiscoveryEntry.actor_url is String(URL_LIMIT) under a unique B-tree index, whose entries are limited
            # to about 2704 bytes: one such row would fail the source's whole upsert, so it is dropped here. Bytes,
            # not characters, because a multi-byte url within URL_LIMIT characters can still exceed the index.
            # The url itself is not logged; it may be huge.
            current_app.logger.info(f'discovery: {entry.get("source")} entry skipped: over-long actor_url '
                                    f'({_utf8_length(entry["actor_url"])} bytes)')
            continue
        actor_url = clean_https_url(entry.get('actor_url'))
        name = clean_name(entry.get('name'))
        host = entry.get('host').strip().lower() if isinstance(entry.get('host'), str) else ''
        if actor_url is None or name is None or len(host) > HOST_LIMIT or urlparse(actor_url).hostname != host:
            continue
        if actor_url in seen or per_host.get(host, 0) >= per_host_limit or exclude(host) or is_bad_name(name):
            continue
        seen.add(actor_url)
        per_host[host] = per_host.get(host, 0) + 1
        known = {key: entry.get(key) for key in sources.ENTRY_KEYS}   # a peer's extra keys are not carried on
        kept.append({**known, 'actor_url': actor_url, 'name': name, 'host': host,
                     'avatar': clean_https_url(entry.get('avatar')),
                     'followers': sources.as_count(entry.get('followers')),
                     'nsfw': entry.get('nsfw') is True or looks_nsfw(name)})
    return kept


def upsert_entries(entries, now) -> int:
    if not entries:
        return 0
    rows = [{'kind': e['kind'], 'platform': e['platform'], 'actor_url': e['actor_url'], 'name': e['name'],
             'host': e['host'], 'avatar_url': e['avatar'], 'followers': e['followers'], 'nsfw': e['nsfw'],
             'source': e['source'], 'first_seen': now, 'last_seen': now} for e in entries]
    statement = insert(DiscoveryEntry).values(rows)
    statement = statement.on_conflict_do_update(index_elements=['actor_url'],
                                                set_={column: statement.excluded[column] for column in _UPDATED})
    db.session.execute(statement)
    db.session.commit()
    return len(rows)


def expire_entries(now) -> int:
    expired = db.session.query(DiscoveryEntry).filter(
        DiscoveryEntry.last_seen < now - timedelta(days=EXPIRY_DAYS)).delete(synchronize_session=False)
    db.session.commit()
    return expired



def _refresh_source(source, fetch, exclude, now):
    """One directory source fetched and stored; 'failed', logged, when either goes wrong."""
    try:
        fetched = fetch(exclude)
    except sources.DiscoverySourceError as error:
        current_app.logger.warning(f'discovery: {source} skipped: {error}')
        return 'failed'
    except Exception:  # not bare: a worker shutdown must propagate. One broken source must not stop the rest.
        current_app.logger.exception(f'discovery: {source} failed')
        db.session.rollback()
        return 'failed'
    try:
        return upsert_entries(clean_entries(fetched, exclude, source_limit(source), host_limit(source)), now)
    except Exception:
        current_app.logger.exception(f'discovery: {source} could not be stored')
        db.session.rollback()
        return 'failed'


def refresh_discovery(now=None) -> dict:
    now = now or utcnow()
    isolated = peertube_isolated_hosts()
    banned_domains = banned_domain_names()

    def exclude(host):
        return host_is_excluded(host, isolated, banned_domains)

    results = {}
    for source, fetch in FETCHERS.items():
        with timed(f'refresh {source}'):
            results[source] = _refresh_source(source, fetch, exclude, now)
    results['expired'] = expire_entries(now)
    return results
