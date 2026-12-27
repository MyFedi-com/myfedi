"""The daily discovery refresh, `flask refresh_discovery`: reads every directory source, stores its entries and drops
the expired. Never run on a request."""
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
# The whole Castopod index is kept: about 1900 podcasts
SOURCE_LIMITS = {castopod.SOURCE: 2500}
# Big Castopod hosts list 60-90 podcasts each
HOST_LIMITS = {castopod.SOURCE: 100}
HOST_LIMIT = 255  # the length of DiscoveryEntry.host

FETCHERS = {
    peertube.SOURCE: peertube.fetch_peertube_channels,
    castopod.SOURCE: castopod.fetch_castopod_podcasts,
    mastodon.SOURCE: mastodon.fetch_mastodon_people,
    pixelfed.CURATED_SOURCE: pixelfed.fetch_pixelfed_org_people,   # before fedidb, which leaves its hosts out
    pixelfed.SOURCE: pixelfed.fetch_pixelfed_people,
}

_UPDATED = ('kind', 'platform', 'name', 'host', 'avatar_url', 'followers', 'nsfw', 'source', 'last_seen')


def _utf8_length(value: str) -> int:
    """The length in UTF-8 bytes; a lone surrogate from a peer's JSON is counted, not raised."""
    return len(value.encode('utf-8', 'surrogatepass'))


def source_limit(source: str) -> int:
    """The most entries kept from one source."""
    return SOURCE_LIMITS.get(source, MAX_PER_SOURCE)


def host_limit(source: str) -> int:
    """The most entries kept from one host of a source."""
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
            # The unique index on actor_url takes about 2704 bytes, and one longer row would fail the whole upsert.
            # Bytes, as a multi-byte URL within URL_LIMIT characters can exceed that. The URL is not logged: it may be
            # huge.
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
        known = {key: entry.get(key) for key in sources.ENTRY_KEYS}
        kept.append({**known, 'actor_url': actor_url, 'name': name, 'host': host,
                     'avatar': clean_https_url(entry.get('avatar')),
                     'followers': sources.as_count(entry.get('followers')),
                     'nsfw': entry.get('nsfw') is True or looks_nsfw(name)})
    return kept


def upsert_entries(entries, now) -> int:
    """Insert or update entries by actor URL, as seen at `now`; how many. Pass clean_entries' result: nothing is checked
    here."""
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
    """Delete the entries no source has listed for EXPIRY_DAYS; how many."""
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
    except Exception:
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
    """Refresh every source, then expire old entries. Returns each source's stored count, or 'failed', and the number
    expired; one broken source does not stop the rest."""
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
