"""Who signed this ActivityPub GET, and may that signer see a given audience (spec
2026-10-10-ap-security-track-design.md, "Shared helpers"). Used by /activities, /private_message, the post and comment
routes and secure mode.

An account signer is only looked up among the Users and Communities stored here, never fetched. A server's own actor
(Lemmy's site actor, Mastodon's /actor) is never stored as an account: under secure mode its key is fetched once from
a server this instance federates with and kept on its Instance row (spec
2026-12-10-secure-mode-instance-signers-design.md).
"""
import json
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
from flask import g, make_response, request
from sqlalchemy import or_

import app.extensions as app_pkg
from app.extensions import db
from app.activitypub.actor_lookup import find_actor_by_url
from app.activitypub.signature import GET_REQUIRED, HttpSignature, VerificationError, is_rfc9421, request_key_id, \
    signed_get_capped, verify_refreshing_key
from app.activitypub.util import is_instance_or_relay_actor
from app.activitypub.addressing import AS_PUBLIC
from app.activitypub.handles import _federates_with
from app.activitypub.objects import host_of
from app.clock import utcnow
from app.bearer import bearer_credentials
from app.constants import AP_MEDIA_TYPES
from app.federation_urls import MissingInstanceKey, instance_actor_signing
from app.models import Community, CommunityMember, Instance, User, UserFollower
from app.storefront import acting_domain
from app.utils import is_activitypub_request

ADDRESS_FIELDS = ('to', 'cc', 'audience', 'bto', 'bcc')
BLIND_FIELDS = ('bto', 'bcc')   # AS2 §7: removed before an activity is delivered or shown


def without_blind_addressing(activity: dict) -> dict:
    """A copy of `activity` with bto and bcc removed from it and from each `object` nested in it, for delivery or for
    serving. The original keeps them: who it entitles is read from there."""
    copy = {key: value for key, value in activity.items() if key not in BLIND_FIELDS}
    if isinstance(copy.get('object'), dict):
        copy['object'] = without_blind_addressing(copy['object'])
    return copy

# A response whose content depends on who signed the request must never be stored by a shared cache.
PRIVATE_HEADERS = {'Cache-Control': 'private, no-store', 'Vary': 'Accept, Signature'}

# How many trailing path segments a keyId may carry past its actor id ('<actor>/main-key' is GoToSocial's).
_KEY_PATH_TRIMS = 2


def _owner_candidates(key_id: str) -> list[str]:
    """Actor ids a keyId may belong to, most specific first, all on the keyId's own host, or [] when it names none.

    The first keeps the path and query exactly (R-SECUREACTORS: Lemmy's site actor is 'https://host/', WordPress
    authors are 'https://host/?author=1'); then without its trailing slash and query; then with up to _KEY_PATH_TRIMS
    trailing segments trimmed (GoToSocial's '/main-key'). A wrong candidate is harmless: the signature must verify
    against that actor's own key.
    """
    owner = key_id.split('#', 1)[0].strip()
    host = host_of(owner)
    if not host:
        return []
    parsed = urlparse(owner)
    if not parsed.scheme:   # '//host/path' would give '://host...', which names no host
        return []
    try:
        port = parsed.port
    except ValueError:
        return []
    base = f'{parsed.scheme.lower()}://{host}'
    if port and port not in (80, 443):
        base += f':{port}'
    candidates = [base + parsed.path + (f'?{parsed.query}' if parsed.query else '')]
    path = parsed.path.rstrip('/')
    if base + path != candidates[0]:
        candidates.append(base + path)
    for _ in range(_KEY_PATH_TRIMS):
        path = path.rsplit('/', 1)[0]
        if not path:
            break
        candidates.append(base + path)
    return candidates


def signed_requester_actor():
    """The stored User or Community whose key validly signed the current GET, or else the InstanceSigner of a peer
    server whose own actor signed it (instance_signer), or None.

    GET_REQUIRED is enforced whatever SIG_REQUIRED_HEADERS_ENFORCE says: with `date` unsigned the Date check means
    nothing. An RFC 9421 GET needs no Date; verify_request checks its signed `created` time.
    """
    key_id = request_key_id(request)
    if not key_id:
        return None
    if not is_rfc9421(request):
        try:
            HttpSignature.check_date(request)
        except VerificationError:
            return None
    for candidate in _owner_candidates(key_id):
        actor = find_actor_by_url(candidate)
        if not actor or not getattr(actor, 'public_key', None):
            continue
        try:
            HttpSignature.verify_request(request, actor.public_key, GET_REQUIRED, enforce=True)
        except (VerificationError, ValueError):
            return None
        return actor
    return instance_signer(key_id)


# --- R-SECURESIGNERS: a peer server's own actor as a signer (spec 2026-12-10-secure-mode-instance-signers-design.md) ---

# At most this many server-actor key fetches per minute across every server: one request naming many known hosts
# must not turn this instance into a fetcher. Each host also waits KEY_REFETCH_SECONDS between its own fetches.
INSTANCE_SIGNER_FETCHES_PER_MINUTE = 20
INSTANCE_SIGNER_MAX_BYTES = 64 * 1024
INSTANCE_SIGNER_MAX_SECONDS = 5


@dataclass(frozen=True)
class InstanceSigner:
    """A peer server's own actor that signed the current GET. Not a User: a server actor is never kept as an
    account. audience_entitles reads only its id, so it gets the host rules any signer from its server gets."""
    ap_profile_id: str
    instance_id: int

    def public_url(self) -> str:
        return self.ap_profile_id


def server_actor_key(document, owner: str, key_id: str) -> str | None:
    """The PEM `document` publishes for `key_id`, or None unless it is `owner`'s server actor: its id is `owner`, it
    stands for a whole server (is_instance_or_relay_actor), and a publicKey entry (one object or a list) has `key_id`
    and `owner`.
    """
    if not isinstance(document, dict) or document.get('id') != owner or not is_instance_or_relay_actor(document):
        return None
    keys = document.get('publicKey')
    for key in keys if isinstance(keys, list) else [keys]:
        if not isinstance(key, dict):
            continue
        pem = key.get('publicKeyPem')
        if key.get('id') == key_id and key.get('owner') == owner and isinstance(pem, str) and pem:
            return pem
    return None


def server_actor_url(key_id: str) -> str | None:
    """The server actor `key_id` names, or None unless it has a server actor's shape, so that a keyId cannot steer the
    fetch to another port or path.

    The shape is https with no userinfo, port, query or parameters, and a path of '/' (Lemmy), '/actor' (Mastodon,
    PieFed), '/i/actor' (Mbin) or '/users/<its host>' (GoToSocial, whose keyId adds '/main-key').
    """
    owner = key_id.split('#', 1)[0].strip()
    try:
        parsed = urlparse(owner)
        port = parsed.port
    except ValueError:
        return None
    host = host_of(owner)
    if parsed.scheme != 'https' or not host or parsed.username is not None or parsed.password is not None \
            or port is not None or parsed.query or parsed.params or parsed.netloc.lower() != host:
        return None
    path = parsed.path
    if path == f'/users/{host}/main-key':   # GoToSocial's keyId is '<actor>/main-key', a path rather than a fragment
        path = f'/users/{host}'
    if path not in ('/', '/actor', '/i/actor', f'/users/{host}'):
        return None
    return f'https://{host}{path}'


def _within_fetch_budget() -> bool:
    budget_key = f'instance-signer-budget:{int(time.time() // 60)}'
    count = app_pkg.redis_client.incr(budget_key)
    if count == 1:
        app_pkg.redis_client.expire(budget_key, 120)
    return count <= INSTANCE_SIGNER_FETCHES_PER_MINUTE


def _fetch_server_actor_key(owner: str, key_id: str) -> str | None:
    """The key `owner` publishes for `key_id` now, by a signed, capped GET as our instance actor; None when the
    budget is spent, on any failure, or when the document is not that server's actor (server_actor_key)."""
    if not _within_fetch_budget():
        return None
    try:
        private_key, our_key_id = instance_actor_signing(acting_domain())
        status, body = signed_get_capped(owner, private_key, our_key_id, INSTANCE_SIGNER_MAX_BYTES,
                                         INSTANCE_SIGNER_MAX_SECONDS)
    except (MissingInstanceKey, httpx.HTTPError, ValueError):
        return None
    if status != 200 or body is None:
        return None
    try:
        document = json.loads(body)
    except ValueError:
        return None
    return server_actor_key(document, owner, key_id)


def _secure_mode_on() -> bool:
    site = getattr(g, 'site', None)
    return site is not None and bool(site.require_signed_fetch)


def instance_signer(key_id: str) -> InstanceSigner | None:
    """The InstanceSigner whose server actor validly signed the current GET as `key_id`, else None.

    Its server must already have an Instance row, not be gone for good and be federated with; no row is made here.
    Under secure mode a missing or rotated key is fetched once, within verify_refreshing_key's gates and a per-minute
    budget. Without secure mode nothing is fetched.
    """
    owner = server_actor_url(key_id)
    if owner is None:
        return None
    host = host_of(owner)
    instance = db.session.query(Instance).filter(Instance.domain == host).first()
    if instance is None or instance.gone_forever or not _federates_with(host):
        return None
    stored = instance.server_actor_public_key if instance.server_actor_id == owner else None

    def store(pem: str) -> None:
        instance.server_actor_id = owner
        instance.server_actor_public_key = pem
        instance.server_actor_key_at = utcnow()
        db.session.commit()

    try:
        verify_refreshing_key(request, stored, GET_REQUIRED, enforce=True,
                              owner_url=owner if _secure_mode_on() else None,
                              rate_key=f'instance-signer:{owner}',
                              fetch_key=lambda: _fetch_server_actor_key(owner, key_id), store_key=store)
    except (VerificationError, ValueError):
        return None
    return InstanceSigner(ap_profile_id=owner, instance_id=instance.id)


def addressees_of(doc) -> list[str]:
    """Every addressee of an object or activity: to, cc, audience, bto and bcc, in that order."""
    if not isinstance(doc, dict):
        return []
    result = []
    for field in ADDRESS_FIELDS:
        value = doc.get(field)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, dict):
                item = item.get('id')
            if isinstance(item, str) and item:
                result.append(item)
    return result


def _actor_id(actor) -> str:
    return (actor.ap_profile_id or actor.public_url()).lower()


def _followers_url(local_actor) -> str:
    return (local_actor.ap_followers_url or f'{local_actor.public_url()}/followers').lower()


def _host_prefixes(host: str):
    return f'https://{host}/', f'http://{host}/'


def _hosts_a_follower(local_actor, requester, host: str) -> bool:
    """True when `requester` follows `local_actor`, or another account on `host` does (accepted, not banned)."""
    https_prefix, http_prefix = _host_prefixes(host)
    on_host = or_(User.ap_profile_id.startswith(https_prefix, autoescape=True),
                  User.ap_profile_id.startswith(http_prefix, autoescape=True),
                  User.id == (requester.id if isinstance(requester, User) else None))
    if isinstance(local_actor, User):
        query = db.session.query(UserFollower).join(User, User.id == UserFollower.remote_user_id).filter(
            UserFollower.local_user_id == local_actor.id,
            UserFollower.is_inward.is_(True),
            UserFollower.is_accepted.is_(True),
            on_host)
    elif isinstance(local_actor, Community):
        query = db.session.query(CommunityMember).join(User, User.id == CommunityMember.user_id).filter(
            CommunityMember.community_id == local_actor.id,
            CommunityMember.is_banned.is_(False),
            on_host)
    else:
        return False
    return db.session.query(query.exists()).scalar()


def audience_entitles(addressees: list[str], requester, local_actor=None) -> bool:
    """May `requester` (signed_requester_actor()'s answer, possibly None) see something addressed to `addressees`?

    Yes for: 1. a public addressee; 2. the requester itself; 3. an addressed actor on the requester's host; 4.
    local_actor's followers collection, when the requester or another account on its host is an accepted follower (or
    member). Rules 3 and 4 hold because bulk delivery already went to that host's shared inbox.
    """
    if any(addressee in AS_PUBLIC for addressee in addressees):
        return True
    if requester is None:
        return False
    lowered = [addressee.lower() for addressee in addressees]
    requester_id = _actor_id(requester)
    if requester_id in lowered:
        return True
    requester_host = host_of(requester_id)
    if not requester_host:
        return False
    if any(not addressee.endswith('/followers') and host_of(addressee) == requester_host for addressee in lowered):
        return True
    if local_actor is not None and _followers_url(local_actor) in lowered:
        return _hosts_a_follower(local_actor, requester, requester_host)
    return False


# Routes secure mode never refuses: the instance actor (a peer needs its key before it can check anything), WebFinger
# and NodeInfo. '/actor' covers '/actor/outbox' but not '/actors'; a prefix ending in '/' matches everything under it.
SIGNED_FETCH_EXEMPT_PREFIXES = ('/actor', '/.well-known/', '/nodeinfo/')

# Paths exempt only exactly: the site root answers with the same instance actor. Lemmy fetches it unsigned to check a
# site-wide Block that names it as `target`, and refuses the Block when it gets a 401.
SIGNED_FETCH_EXEMPT_EXACT = ('/',)

# Routes that answer ActivityPub JSON whatever the Accept header says, so secure mode always covers them.
# /activity_result/ is left out: it answers only 'Ok' or an error for an activity the asking peer sent itself.
SIGNED_FETCH_AP_ONLY_PREFIXES = ('/activities/', '/quote_boost_auth')

# R-SECUREACTORS: actor documents secure mode answers in minimal form instead of refusing, so that a peer signing with
# an actor unknown here can still learn a key. An actor's collections stay refused.
MINIMAL_ACTOR_ENDPOINTS = ('activitypub.user_profile', 'activitypub.community_profile', 'activitypub.feed_profile')

# What the minimal actor document keeps: what verifying a signature and delivering need, plus addresses whose contents
# stay refused unsigned. Among them:
# - alsoKnownAs: Mastodon checks a Move's target with an unsigned fetch and needs its aliases.
# - outbox: Lemmy cannot parse a Person or Group without one, and drops every activity from that signer.
# - the rest: the person's own C2S client fetches the actor unsigned to find them (followers, liked and following: the
#   Owner, 2026-12-19; notifications: spec 2026-12-19-c2s-notifications-read-design N6; communities:
#   2026-12-20-c2s-communities-read-design K1; timelines and Tube: 2026-12-21-c2s-timelines-read-design T1; person:
#   2026-12-23-c2s-profiles-design P1; mutes and filters: 2026-12-26-c2s-mutes-filters-design F1; feeds and topics:
#   2026-12-26-c2s-feeds-topics-design G1).
MINIMAL_ACTOR_FIELDS = ('@context', 'id', 'type', 'preferredUsername', 'inbox', 'outbox', 'followers', 'following',
                        'liked', 'notifications', 'communities', 'communityDirectory', 'conversations', 'blocked', 'person',
                        'followingTimeline', 'localTimeline', 'federatedTimeline', 'communitiesTimeline',
                        'tubeTrending', 'tubeRecent', 'tubeSubscriptions', 'tubeLocal', 'bookmarks', 'search',
                        'tagPosts', 'blockedCommunities', 'blockedServers', 'blockedWebsites', 'muted', 'filters',
                        'feeds', 'feedDirectory', 'topics', 'publicKey', 'alsoKnownAs')
# The endpoints a minimal document keeps, none of which tells anything about the actor: the shared inbox, and what a
# C2S client needs (OAuth: C2S spec 2026-12-18 §1; uploadMedia: 2026-12-23-c2s-media-upload-design U1; proxyUrl:
# 2026-12-25-c2s-links-design L1)
MINIMAL_ACTOR_ENDPOINT_NAMES = ('sharedInbox', 'oauthAuthorizationEndpoint', 'oauthTokenEndpoint', 'uploadMedia',
                                'proxyUrl')

# Routes a C2S client reads unsigned with its Bearer token (C2S spec 2026-12-18 §3): secure mode leaves such a request
# to the route, which serves the token's owner and refuses anyone else (bearer_read_refused). Specs:
# 2026-12-19-c2s-inbox-read-design I5, 2026-12-19-c2s-liked-read-design L5, 2026-12-19-c2s-following-read-design F5.
BEARER_READ_ENDPOINTS = ('activitypub.user_outbox', 'activitypub.read_user_inbox', 'activitypub.user_liked',
                         'activitypub.user_following', 'activitypub.user_notifications',
                         'activitypub.user_communities', 'activitypub.user_community_directory',
                         'activitypub.user_community_posts', 'activitypub.user_post_comments',
                         'activitypub.user_conversations', 'activitypub.user_conversation',
                         'activitypub.user_blocked', 'activitypub.user_timeline', 'activitypub.user_tube',
                         'activitypub.user_person', 'activitypub.user_person_posts', 'activitypub.user_person_comments',
                         'activitypub.user_media', 'activitypub.user_upload',
                         'activitypub.user_bookmarks',   # the saves (stage 22, S2)
                         'activitypub.user_search',   # search (stage 23, R3)
                         'activitypub.user_tag',   # a tag's posts (stage 26, L5)
                         'activitypub.user_feeds', 'activitypub.user_feed_directory',   # feeds and topics (stage 29, G1)
                         'activitypub.user_feed_posts', 'activitypub.user_topics', 'activitypub.user_topic_posts',
                         'activitypub.user_mutes', 'activitypub.user_filter')   # blocks, mutes, filters (stage 27, F6)

# Set in the WSGI environ, which is per request (g is not, while a test keeps an app context pushed).
_MINIMAL_ACTOR_FLAG = 'pyfedi.minimal_actor_document'
_BEARER_READ_FLAG = 'pyfedi.bearer_read'


def _path_matches(path: str, prefixes) -> bool:
    for prefix in prefixes:
        if prefix.endswith('/'):
            if path.startswith(prefix):
                return True
        elif path == prefix or path.startswith(prefix + '/'):
            return True
    return False


def signed_fetch_exempt(path: str) -> bool:
    return path in SIGNED_FETCH_EXEMPT_EXACT or _path_matches(path, SIGNED_FETCH_EXEMPT_PREFIXES)


def _secure_mode_covers(ap_response: bool = False) -> bool:
    """Whether secure mode governs the current request: it is on, and this is a GET or HEAD for ActivityPub (by its
    Accept header, by an ActivityPub-only route, or, after the fact, by an ActivityPub answer) on no exempt route."""
    if request.method not in ('GET', 'HEAD'):
        return False
    if not (ap_response or is_activitypub_request() or _path_matches(request.path, SIGNED_FETCH_AP_ONLY_PREFIXES)):
        return False
    site = getattr(g, 'site', None)
    if site is None or not site.require_signed_fetch:
        return False
    return not signed_fetch_exempt(request.path)


def signed_fetch_refusal():
    """The 401 secure mode answers an ActivityPub GET or HEAD that no stored actor and no peer server's own actor
    validly signed, else None.

    Two kinds of request are flagged and left to their route instead: actor documents (MINIMAL_ACTOR_ENDPOINTS),
    served in minimal form, and BEARER_READ_ENDPOINTS with a Bearer token, which the route checks
    (bearer_read_refused).
    """
    if not _secure_mode_covers() or signed_requester_actor() is not None:
        return None
    if request.endpoint in MINIMAL_ACTOR_ENDPOINTS:
        request.environ[_MINIMAL_ACTOR_FLAG] = True   # answered by the route, in minimal form (actor_document)
        return None
    if request.endpoint in BEARER_READ_ENDPOINTS and bearer_credentials(request.headers.get('Authorization')):
        request.environ[_BEARER_READ_FLAG] = True   # the route checks the token (bearer_read_refused)
        return None
    return _signature_refusal()


def _signature_refusal():
    response = make_response('', 401)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['WWW-Authenticate'] = 'Signature'
    return response


def bearer_read_refused():
    """Secure mode's 401 for a BEARER_READ_ENDPOINTS request it let through only for its Bearer token, else None. A
    route calls this when the token is not its owner's; otherwise any valid token would read what an unsigned fetch
    may not.
    """
    return _signature_refusal() if request.environ.get(_BEARER_READ_FLAG) else None


def actor_document(actor_data: dict) -> dict:
    """The actor document to serve: `actor_data` itself, or, when secure mode let an unsigned (or unknown-signer)
    fetch through to an actor route, only its MINIMAL_ACTOR_FIELDS and its MINIMAL_ACTOR_ENDPOINT_NAMES."""
    if not request.environ.get(_MINIMAL_ACTOR_FLAG):
        return actor_data
    minimal = {field: actor_data[field] for field in MINIMAL_ACTOR_FIELDS if field in actor_data}
    given = actor_data.get('endpoints') or {}
    endpoints = {name: given[name] for name in MINIMAL_ACTOR_ENDPOINT_NAMES if given.get(name)}
    if endpoints:
        minimal['endpoints'] = endpoints
    return minimal


def secure_mode_cache_headers(response):
    """Make `response` private and vary on the signature when secure mode covers it, since a proxy cache would hand
    the signer's copy to an unsigned requester. A no-store answer is left alone.

    A minimal actor document is the same for everyone, so it keeps the route's public cache policy and only varies on
    the signature.
    """
    if response.cache_control.no_store or not _secure_mode_covers(response.mimetype in AP_MEDIA_TYPES):
        return response
    if request.environ.get(_MINIMAL_ACTOR_FLAG):
        response.vary.add('Signature')
        return response
    response.cache_control.public = False
    response.cache_control.s_maxage = None
    response.cache_control.private = True
    response.vary.add('Signature')
    return response
