"""Who signed this ActivityPub GET, and may that signer see a given audience.

Security track (docs/superpowers/specs/2026-10-10-ap-security-track-design.md, "Shared helpers"). One answer
used by /activities, /private_message, the post and comment routes and secure mode, so a fix to who is entitled
lands everywhere at once.

Identifying an account signer never fetches: only Users and Communities already stored here are considered. A peer
server's own actor (Lemmy's site actor, Mastodon's /actor) is never stored as an account, so under secure mode its key
is learned with one bounded, rate-limited fetch from a server this instance already federates with, and kept on its
Instance row (spec 2026-12-10-secure-mode-instance-signers-design.md). Without secure mode nothing is fetched.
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
    """Actor ids a keyId may belong to, most specific first, all on the keyId's own host.

    The fragment is dropped (Mastodon '#main-key'), the host is lowercased and a default port removed
    (Review Focus 3). The first candidate keeps the path exactly, root slash and query included (R-SECUREACTORS:
    Lemmy's site actor is 'https://host/', WordPress authors are 'https://host/?author=1'); then the path without
    its trailing slash and query, and up to _KEY_PATH_TRIMS trailing path segments trimmed (GoToSocial '/main-key').
    A wrong candidate is harmless: the signature still has to verify against that actor's own key."""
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
    """The stored User or Community whose key validly signed the current GET; failing that, the InstanceSigner of a
    peer server whose own actor signed it (instance_signer); else None.

    GET_REQUIRED is enforced whatever SIG_REQUIRED_HEADERS_ENFORCE says: authorized fetch is a new privilege, and
    with `date` unsigned the Date check below would mean nothing. An RFC 9421 GET needs no Date: verify_request
    checks its signed `created` time instead, and GET_REQUIRED maps onto "@method" and "@target-uri"."""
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
    """The PEM `document` publishes for `key_id`, when it is `owner`'s server actor: its id is `owner` exactly, it
    stands for a whole server (is_instance_or_relay_actor), and a publicKey entry (one object or a list of them) has
    `key_id` as its id and `owner` as its owner. Else None."""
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
    """The server actor `key_id` names, when it has a server actor's shape: https, no userinfo, explicit port, query
    or parameters, and a path of '/' (Lemmy), '/actor' (Mastodon, PieFed), '/i/actor' (Mbin) or '/users/<its host>'
    (GoToSocial, whose keyId is that path followed by '/main-key'). Else None: a keyId cannot steer the fetch to another port or path of a server we federate with."""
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

    Only a keyId of a server actor's shape (server_actor_url), on a server this instance already has an Instance row
    for, not gone for good, and federated with (the allowlist when it is on, else the ban list); no row is made here.
    Its stored key is used when the keyId names the same actor; under secure mode a missing or rotated key is fetched
    once (verify_refreshing_key's gates, rate key 'instance-signer:<actor url>', and the per-minute budget). Without
    secure mode nothing is fetched."""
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

    1. a public addressee; 2. the requester itself is addressed; 3. the requester's host hosts an addressed actor
    (followers collections excluded); 4. local_actor's followers collection is addressed and the requester, or
    another account on its host, is an accepted follower (member, for a community). Rules 3 and 4 hold because
    bulk delivery already went to that host's shared inbox."""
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


# Routes secure mode never refuses: the instance actor (whose key a peer needs before it can sign anything at all),
# WebFinger and NodeInfo. A prefix ending in '/' matches by prefix; one without matches exactly or as a whole
# path segment, so '/actor' covers '/actor/outbox' and '/actor/inbox' but not '/actors'.
SIGNED_FETCH_EXEMPT_PREFIXES = ('/actor', '/.well-known/', '/nodeinfo/')

# Paths exempt only exactly: the site root, which answers ActivityPub with the same instance actor /actor serves. A
# site-wide Block names it as its `target`, and Lemmy fetches that unsigned to check the ban: an empty 401 made it
# refuse every one ("Failed to parse object"). Not a prefix: '/' as a prefix would match every path.
SIGNED_FETCH_EXEMPT_EXACT = ('/',)

# Routes that answer ActivityPub JSON whatever the Accept header says, so secure mode covers them even when the
# request does not ask for ActivityPub. Matched as SIGNED_FETCH_EXEMPT_PREFIXES are. /activity_result/ is left out
# on purpose: it answers only 'Ok' or an error for an activity id the asking peer sent itself, which is no content.
SIGNED_FETCH_AP_ONLY_PREFIXES = ('/activities/', '/quote_boost_auth')

# R-SECUREACTORS: actor documents secure mode answers in minimal form instead of refusing. A peer that signs its key
# fetches with an instance actor this instance has never stored could otherwise never learn a key at all. Matched on
# the routed endpoint, so an actor's collections (/u/<name>/outbox, /c/<name>/followers...) stay refused.
MINIMAL_ACTOR_ENDPOINTS = ('activitypub.user_profile', 'activitypub.community_profile', 'activitypub.feed_profile')

# What the minimal actor document keeps: enough to verify a signature and to deliver, nothing about the actor -- but
# its account aliases, which a user publishes so that another server will move an account to it: Mastodon resolves a
# Move's target with an unsigned fetch first, and would read a minimal document without them as "no back-reference".
# outbox is kept as Mastodon's own minimal document keeps it: Lemmy cannot parse a Person or Group without one, and
# drops every activity whose signer it fetched that way. The outbox itself stays refused to an unsigned fetch.
# followers is kept for the same reason as outbox: its address only, while the collection stays refused unsigned. A C2S
# client fetches its person's actor unsigned and addresses a followers-only post to it (the Owner, 2026-12-19).
# liked likewise: its address only, from which the person's own C2S client reads their likes with their token (C2S
# stage 3); the collection, its public count included, stays refused unsigned (the Owner, 2026-12-19). following
# the same way, for the person's C2S client to read whom they follow (C2S stage 4, the Owner, 2026-12-19). And
# notifications, a person's own (C2S stage 5, spec 2026-12-19-c2s-notifications-read-design N6): its address only, and
# `streams`, which lists the same address, is left out. And communities and communityDirectory, the person's own
# community reads (C2S stage 6, spec 2026-12-20-c2s-communities-read-design K1): their addresses only.
# The timelines and Tube's lists likewise (spec 2026-12-21-c2s-timelines-read-design T1).
# And person, the owner's read of a person (C2S stage 19, spec 2026-12-23-c2s-profiles-design P1): its address only.
# And the owner's lists of blocks, mutes and filters (C2S stage 27, spec 2026-12-26-c2s-mutes-filters-design F1):
# their addresses only. And the owner's feeds and topics (C2S stage 29, spec 2026-12-26-c2s-feeds-topics-design G1):
# their addresses only.
MINIMAL_ACTOR_FIELDS = ('@context', 'id', 'type', 'preferredUsername', 'inbox', 'outbox', 'followers', 'following',
                        'liked', 'notifications', 'communities', 'communityDirectory', 'conversations', 'blocked', 'person',
                        'followingTimeline', 'localTimeline', 'federatedTimeline', 'communitiesTimeline',
                        'tubeTrending', 'tubeRecent', 'tubeSubscriptions', 'tubeLocal', 'bookmarks', 'search',
                        'tagPosts', 'blockedCommunities', 'blockedServers', 'blockedWebsites', 'muted', 'filters',
                        'feeds', 'feedDirectory', 'topics', 'publicKey', 'alsoKnownAs')
# The endpoints a minimal document keeps: the shared inbox, and the OAuth endpoints a C2S client needs before it has
# a token (C2S spec 2026-12-18 §1); all name the domain, none the actor. And uploadMedia, where the owner's client
# sends a picture (C2S stage 20, spec 2026-12-23-c2s-media-upload-design U1): its address only. And proxyUrl and
# tagPosts, where it opens what an address names and reads a tag's posts (C2S stage 26, spec
# 2026-12-25-c2s-links-design L1, L5): their addresses only.
MINIMAL_ACTOR_ENDPOINT_NAMES = ('sharedInbox', 'oauthAuthorizationEndpoint', 'oauthTokenEndpoint', 'uploadMedia',
                                'proxyUrl')

# Routes a C2S client reads unsigned with its Bearer token (C2S spec 2026-12-18 §3): secure mode leaves such a request
# to the route, which serves the token's owner and refuses anyone else as secure mode would (bearer_read_refused).
# The inbox (C2S stage 2, spec 2026-12-19-c2s-inbox-read-design I5) and the liked collection's items (stage 3,
# spec 2026-12-19-c2s-liked-read-design L5) and the following collection's items (stage 4, spec
# 2026-12-19-c2s-following-read-design F5) and the notifications (stage 5, N5) are read by their owner only.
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
    """The 401 secure mode answers an ActivityPub GET or HEAD that no stored actor, and no peer server's own actor
    (instance_signer), validly signed, else None.

    An unknown account signer is refused; a server actor is learned once from a server we federate with. A user,
    community or feed actor document (MINIMAL_ACTOR_ENDPOINTS) is not refused but flagged, and its route serves the
    minimal form (actor_document)."""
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
    """For a BEARER_READ_ENDPOINTS route whose Bearer token is not its owner's: secure mode's 401 when secure mode let
    the request through only for that token, else None. Without it any valid token would read what secure mode keeps
    from an unsigned fetch."""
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
    """Under secure mode an ActivityPub answer was earned by a signature, so no shared cache may hand it on: a proxy
    cache answers before before_request runs, and an unsigned requester would get the signer's copy. The answer is
    made private (the signer's own max-age stays) and varies on the signature. A no-store answer is left alone.

    A minimal actor document (actor_document) is the same for every unsigned requester and holds only public key
    material, so it keeps the route's public cache policy: varying on the signature keeps it from ever answering a
    signed request, and the signer's full document is private."""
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
