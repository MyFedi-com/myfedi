from __future__ import annotations

import time
from datetime import timedelta
from random import randint

import httpx
from sqlalchemy import or_

from app.activitypub.actor_lookup import hosted_domain_of
from app.extensions import cache
from app.constants import AP_FETCH_ACCEPT
from app.activitypub.util import actor_json_to_model, get_request, refresh_community_profile, refresh_feed_profile, \
    refresh_user_profile, signed_get_request
from app.activitypub.handles import canonical_handle, webfinger_self_link_allowed
from app.activitypub.objects import extract_domain_and_actor, normalise_actor_string
from app.discovery.podcast import podcast_community_for
from app.federation_urls import instance_actor_signing
from app.models import User, Community, Feed, Blocklist
from app.local_names import find_local_user, local_named  # noqa: F401 -- find_local_user is this module's too
from app.storefront import acting_domain
from app.utils import utcnow, low_value_reposters
import app.shared.blocklist as shared_blocklist   # the module: it reaches this one through app.activitypub


def schedule_actor_refresh(actor, override=False):
    """Schedule an async refresh of actor data if needed. A gone Group is never refetched (final review M3): its
    origin answers 410, which stamps no ap_fetched_at, so every lookup would schedule one more wasted fetch."""
    if isinstance(actor, Community) and actor.is_gone():
        return
    if not actor.is_local() and (
        actor.ap_fetched_at is None or actor.ap_fetched_at < utcnow() - timedelta(days=1) or override):
        refresh_in_progress = cache.get(f'refreshing_{actor.id}')
        if not refresh_in_progress:
            cache.set(f'refreshing_{actor.id}', True, timeout=300)

            if isinstance(actor, User):
                refresh_user_profile(actor.id)
            elif isinstance(actor, Community):
                refresh_community_profile(actor.id)
            elif isinstance(actor, Feed):
                refresh_feed_profile(actor.id)
            elif isinstance(actor, Blocklist):

                shared_blocklist.sync_remote_blocklist(actor.id)


def fetch_remote_actor_data(url: str, retry=False, retry_count=1):
    """Fetch actor data. Only a housekeeping Celery task passes retry: the inbox and web requests must not sleep (D775)."""
    if not retry:
        retry_count = 0
    for attempt in range(retry_count + 1):
        response = None
        try:
            response = get_request(url, headers={'Accept': AP_FETCH_ACCEPT}, retry=retry)
            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError:
                    return None

            elif response.status_code == 401:
                signed_response = None
                try:   # MissingInstanceKey is caught below with the rest: no key, no signed fetch
                    private_key, key_id = instance_actor_signing(acting_domain())
                    signed_response = signed_get_request(url, private_key, key_id)
                    try:
                        return signed_response.json()
                    except ValueError:
                        return None
                except Exception:
                    return None
                finally:
                    if signed_response is not None:
                        signed_response.close()

            elif response.status_code in (429, 502, 503, 504):
                # Retryable server errors
                if attempt < retry_count:
                    time.sleep(randint(3, 10))
                    continue
                else:
                    return None

            # Any other status code → give up
            return None

        # These exceptions usually mean "server is overloaded", so retry
        except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.WriteTimeout, httpx.ReadError, httpx.RemoteProtocolError):
            if attempt < retry_count:
                time.sleep(randint(3, 10))
                continue
            else:
                return None

        except httpx.HTTPError:
            # Non-retryable network issues (DNS fail, unreachable, SSL error, etc.)
            return None

        finally:
            if response is not None:
                response.close()

    return None


def fetch_actor_from_webfinger(address: str, server: str, retry=False):
    """Fetch actor data using webfinger protocol. Sleeps and retries only when retry is passed (D775)."""
    try:
        webfinger_data = get_request(f"https://{server}/.well-known/webfinger",
                                     params={'resource': f"acct:{address}@{server}"}, retry=retry)
    except httpx.HTTPError:
        if not retry:
            return None
        time.sleep(randint(3, 10))
        try:
            webfinger_data = get_request(f"https://{server}/.well-known/webfinger",
                                         params={'resource': f"acct:{address}@{server}"}, retry=True)
        except Exception:
            return None

    content_type = webfinger_data.headers.get('Content-Type', '').lower()

    if webfinger_data.status_code == 200 and ('application/jrd+json' in content_type or 'application/json' in content_type):
        webfinger_json = webfinger_data.json()
        webfinger_data.close()

        for link in webfinger_json.get('links', []):
            if link.get('rel') == 'self':
                if 'href' not in link:  # a peer may advertise several, so keep walking
                    continue
                if not webfinger_self_link_allowed(link['href'], address, server):
                    return None
                type_header = link.get('type', AP_FETCH_ACCEPT)
                try:
                    actor_data = get_request(link['href'], headers={'Accept': type_header}, retry=retry)
                except httpx.HTTPError:
                    if not retry:
                        return None
                    time.sleep(randint(3, 10))
                    try:
                        actor_data = get_request(link['href'], headers={'Accept': type_header}, retry=True)
                    except Exception:
                        return None

                if actor_data.status_code == 200:
                    try:
                        actor_json = actor_data.json()
                        actor_data.close()
                        return actor_json
                    except Exception:
                        actor_data.close()
    else:
        webfinger_data.close()

    return None


def create_actor_from_remote(actor_address: str, community_only=False,
                             feed_only=False, retry=False) -> User | Community | Feed | None:
    """Create a new actor from remote data. None for an actor on a domain this site hosts, which is never fetched."""
    if hosted_domain_of(actor_address):
        return None
    if actor_address.startswith('https://') or actor_address.startswith('http://'):
        server, address = extract_domain_and_actor(actor_address)
        actor_json = fetch_remote_actor_data(actor_address, retry=retry)
    else:
        # Try webfinger
        address, server = normalise_actor_string(actor_address)
        if not address:
            return None
        actor_json = fetch_actor_from_webfinger(address, server, retry=retry)
        if actor_json:
            handle = canonical_handle(actor_json, address, server)   # interop C1 item 9
            if handle is None:
                return None
            address, server, actor_json = handle   # the origin's document, never an alias's copy

    if actor_json:
        actor_model = actor_json_to_model(actor_json, address, server)
        if community_only and isinstance(actor_model, User):
            actor_model = podcast_community_for(actor_model)  # D24: a podcast's Community twin, None once banned

        if community_only and not isinstance(actor_model, Community):
            return None
        if feed_only and not isinstance(actor_model, Feed):
            return None

        if isinstance(actor_model, User) and actor_model.bot:
            cache.delete_memoized(low_value_reposters)

        return actor_model

    return None


