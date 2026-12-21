from __future__ import annotations

import time
from datetime import timedelta
from random import randint
from urllib.parse import urlsplit

import httpx
from flask import current_app
from sqlalchemy import or_

from app.extensions import cache, db
from app.constants import AP_FETCH_ACCEPT
from app.activitypub.util import get_request, signed_get_request, actor_json_to_model, refresh_user_profile, \
    refresh_community_profile, refresh_feed_profile, extract_domain_and_actor, normalise_actor_string, \
    canonical_handle, webfinger_self_link_allowed
from app.discovery.podcast import podcast_community_for
from app.federation_urls import instance_actor_signing
from app.models import User, Community, Feed, Blocklist
from app.local_names import find_local_user, local_named  # noqa: F401 -- find_local_user is this module's too
from app.storefront import acting_domain, current_storefront, domain_for_host, is_hosted_server
from app.utils import utcnow, get_setting, actor_contains_blocked_words, actor_profile_contains_blocked_words, \
    instance_banned, low_value_reposters, instance_allowed
import app.shared.blocklist as shared_blocklist   # the module: it reaches this one through app.activitypub


def find_local_community(actor_url: str) -> Community:
    """Find a local community by URL."""
    return db.session.query(Community).filter(Community.ap_profile_id == actor_url).first()


def podcast_twin_refused(community: Community) -> bool:
    """D24: a podcast's Community shares its id with a User; a ban or deletion of that User hides the Community.
    A remote Group community carries no user_id, so it pays no extra query. A local community stores its creator in
    user_id (A15.1), so it pays one; the ap_profile_id match then tells a twin from a creator."""
    if community is None or not community.user_id:
        return False
    owner = db.session.get(User, community.user_id)
    return owner is not None and owner.ap_profile_id == community.ap_profile_id and (owner.banned or owner.deleted)


def find_local_feed(actor_url: str) -> Feed:
    """Find a local feed by URL."""
    return db.session.query(Feed).filter(Feed.ap_profile_id == actor_url).first()


def find_local_blocklist(actor_url: str) -> Blocklist:
    """Find a local blocklist by URL."""
    return db.session.query(Blocklist).filter(Blocklist.ap_profile_id == actor_url, Blocklist.ap_id == None).first()


def validate_remote_actor(actor_url, actor=None, allow_banned=False):
    if actor_url == 'https://www.w3.org/ns/activitystreams#Public':
        return False
    """Validate if a remote actor is allowed."""
    server, _ = extract_domain_and_actor(actor_url)

    # extract_domain_and_actor yields an empty server for two unrelated inputs,
    # and only one of them is a failure. A URL whose netloc urlparse REFUSED --
    # an unbalanced IPv6 bracket, a doubled '::', an NFKC-confusable host -- has
    # no host to check. A webfinger handle ('alice@example.com') has one, but it
    # sits after the '@' rather than in an authority, because urlparse reads a
    # string with no scheme as pure path. find_actor_or_create accepts handles by
    # design, so the handle must be resolved rather than refused.
    #
    # Both used to reach the instance gate below with server == '', and that gate
    # admitted them: a banned instance evaded its ban by adding one '[' to its
    # actor id, or simply by being referenced as a handle. The pair now fails
    # closed (app/utils.py), so an empty host would be refused there -- but it
    # would refuse the handle too, which is why the host is derived here first.
    if not server and '://' not in actor_url:
        _, server = normalise_actor_string(actor_url)
    if not server:
        return False

    # Check if instance is allowed/banned. One of our own domains is neither: the allowlist and ban list govern the
    # servers we federate with, and we are not one of them (plan C4). Ours by is_hosted_server, the rule every such
    # gate uses: the authority as named (userinfo is never ours) on a port one of our domains answers
    if not is_hosted_server(server):
        if get_setting('use_allowlist', False):
            if not instance_allowed(server):
                return False
        else:
            if instance_banned(server):
                return False

    # Check for blocked words
    if actor_contains_blocked_words(actor_url):
        return False

    # If we have the actor object, check more conditions
    if actor:
        if getattr(actor, 'banned', False) and not allow_banned:  # Blocklists have no 'banned' attribute
            return False
        if isinstance(actor, Community) and podcast_twin_refused(actor) and not allow_banned:
            return False  # D24: a podcast's banned or deleted User hides its Community, cached or not
        if isinstance(actor, User):
            if actor.deleted or actor_profile_contains_blocked_words(actor):
                return False

    return True


def find_remote_actor(actor_url):
    """Find a remote actor in the database."""
    # Check URL patterns to optimize database queries
    if '/u/' in actor_url:
        # URL contains /u/ - likely a user
        actor = db.session.query(User).filter(User.ap_profile_id == actor_url).first()
        if actor:
            return actor
    elif (('/c/' in actor_url and '/p/' not in actor_url) or
          ('/m/' in actor_url and '/t/' not in actor_url)):
        # URL contains /c/ - likely a community
        actor = db.session.query(Community).filter(Community.ap_profile_id == actor_url).first()
        if actor and actor.banned:
            # D1414. This used to look for "a non-banned copy of the community" and
            # fall back to it:
            #
            #     unbanned_actor = db.session.query(Community).filter(
            #         Community.ap_profile_id == actor_url, Community.banned == False).first()
            #     if unbanned_actor is None:
            #         return None
            #     actor = unbanned_actor
            #
            # `Community.ap_profile_id` is `unique=True` (app/models.py:1256), so a second
            # row with this id cannot exist: the only row the second query could match is
            # the banned one it filters out. `unbanned_actor` was therefore always None,
            # `return None` always fired, and `actor = unbanned_actor` was unreachable --
            # which is how it stayed uncovered while every line around it was tested.
            #
            # Collapsed to the refusal the constraint already guarantees. The fallback is
            # only meaningful if that uniqueness is dropped, and
            # tests/test_coverage_tail_224.py asserts the constraint so a migration doing
            # that fails there rather than silently reviving dead code.
            return None
        if actor:
            return actor
    elif '/f/' in actor_url:
        # URL contains /f/ - likely a feed
        actor = db.session.query(Feed).filter(Feed.ap_profile_id == actor_url).first()
        if actor:
            return actor
    elif '/b/' in actor_url:
        # URL contains /b/ - likely a blocklist
        actor = db.session.query(Blocklist).filter(Blocklist.ap_profile_id == actor_url).first()
        if actor:
            return actor
    
    # Fallback to trying everything
    actor = db.session.query(User).filter(User.ap_profile_id == actor_url).first()

    # Look for a remote community if not found as user
    if actor is None:
        actor = db.session.query(Community).filter(Community.ap_profile_id == actor_url).first()
        if actor and actor.banned:
            # D1414. This used to look for "a non-banned copy of the community" and
            # fall back to it:
            #
            #     unbanned_actor = db.session.query(Community).filter(
            #         Community.ap_profile_id == actor_url, Community.banned == False).first()
            #     if unbanned_actor is None:
            #         return None
            #     actor = unbanned_actor
            #
            # `Community.ap_profile_id` is `unique=True` (app/models.py:1256), so a second
            # row with this id cannot exist: the only row the second query could match is
            # the banned one it filters out. `unbanned_actor` was therefore always None,
            # `return None` always fired, and `actor = unbanned_actor` was unreachable --
            # which is how it stayed uncovered while every line around it was tested.
            #
            # Collapsed to the refusal the constraint already guarantees. The fallback is
            # only meaningful if that uniqueness is dropped, and
            # tests/test_coverage_tail_224.py asserts the constraint so a migration doing
            # that fails there rather than silently reviving dead code.
            return None

    # Look for a remote feed if not found as user or community
    if actor is None:
        actor = db.session.query(Feed).filter(Feed.ap_profile_id == actor_url).first()

    if actor is None:
        actor = db.session.query(Blocklist).filter(Blocklist.ap_profile_id == actor_url).first()

    return actor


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


def hosted_domain_of(actor: str):
    """The domain this site hosts that `actor` (a URL, or a name@host handle) is on, else None. Such an actor is
    in the database or nowhere: fetching it would be a request to ourselves (spec 3.4)."""
    if actor.startswith('https://') or actor.startswith('http://'):
        try:
            return domain_for_host(urlsplit(actor).netloc)
        except ValueError:   # an authority urlsplit refuses names no host of ours
            return None
    return domain_for_host(actor.removeprefix('@').rpartition('@')[2]) if '@' in actor else None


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


def find_actor_by_url(actor_url, community_only=False, feed_only=False, allow_banned=False):
    """Find an actor by URL without creating it."""
    """Warning: this function returns None if not found, False if found and banned/deleted"""
    actor_url = actor_url.strip().lower()
    # Any domain this site hosts is local, not only SERVER_NAME: a URL on the onion is looked up here, never fetched
    hosted = hosted_domain_of(actor_url)
    netloc = urlsplit(actor_url).netloc if hosted and '://' in actor_url else ''
    server_name = netloc or current_app.config['SERVER_NAME']

    # Check for local actors first
    if f"{server_name}/c/" in actor_url and "/p/" not in actor_url:
        actor = find_local_community(actor_url)
        if actor and not feed_only:
            return actor
        return None

    if f"{server_name}/f/" in actor_url:
        actor = find_local_feed(actor_url)
        if actor and not community_only:
            return actor
        return None

    if f"{server_name}/b/" in actor_url:
        actor = find_local_blocklist(actor_url)
        if actor and not community_only and not feed_only:
            return actor
        return None

    if f"{server_name}/u/" in actor_url:
        actor = find_local_user(actor_url, allow_banned=allow_banned)
        if actor and not community_only and not feed_only:
            return actor
        return None

    # For remote actors
    if actor_url.startswith('https://') or actor_url.startswith('http://'):
        # D24: a Castopod podcast is a User and a Community with one id; a community lookup wants the Community
        actor = (find_local_community(actor_url) if community_only else None) or find_remote_actor(actor_url)

        if actor:
            if not validate_remote_actor(actor_url, actor):
                return False  # banned actor found
            if community_only and not isinstance(actor, Community):
                return None
            if feed_only and not isinstance(actor, Feed):
                return None

            return actor

    if '@' in actor_url:
        if hosted:   # name@<a hosted domain>: that domain's own account, or nobody
            name = actor_url.removeprefix('@').rpartition('@')[0]
            local = User.query.filter(local_named(User, name, hosted))
            return (local if allow_banned else local.filter(User.banned.is_(False))).first()   # as find_local_user
        user: User = User.query.filter_by(ap_id=actor_url.lower()).first()
        return user
    else:
        domain = current_storefront()   # a bare name is on the storefront's domain, not on every domain that holds it
        user: User = User.query.filter(local_named(User, actor_url, domain)).first()
        if user is None and domain.is_primary:
            user = User.query.filter_by(ap_profile_id=f'{current_app.config["SERVER_URL"]}/u/{actor_url.lower()}',
                                        ap_id=None).first()
        return user

    return None
